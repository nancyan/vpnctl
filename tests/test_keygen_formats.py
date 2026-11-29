import unittest
from unittest.mock import patch, Mock
from tools.keygen import key_material


class KeygenFormatTests(unittest.TestCase):
    @patch("tools.keygen.shutil.which", return_value="/usr/bin/xray")
    @patch("tools.keygen.subprocess.run")
    def test_xray_26_output(self, run, which):
        private = "A" * 43
        public = "B" * 43

        run.return_value = Mock(
            returncode=0,
            stdout=(
                f"PrivateKey: {private}\n"
                f"Password (PublicKey): {public}\n"
                "Hash32: example\n"
            )
        )

        result = key_material("xray")

        self.assertEqual(result["reality_private_key"], private)
        self.assertEqual(result["reality_public_key"], public)


if __name__ == "__main__":
    unittest.main()
