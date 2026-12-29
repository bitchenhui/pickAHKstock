import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from research.publish import fingerprint, prepare, verify_page
from research.card import Card


class PublishTests(unittest.TestCase):
    def test_snapshot_without_cache(self):
        cards = [Card("A", "000001", "示例")]
        html = f'<section data-cards="{fingerprint(cards)}"><article data-key="A_000001" data-known="1">'
        with TemporaryDirectory() as folder, patch("research.publish.subprocess.run") as run:
            path = Path(folder) / "index.html"
            path.write_text(html)
            event = path.with_suffix(".json")
            event.write_text('{"inputs":{"render_only":"true"}}')
            with patch.dict(os.environ, GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME="workflow_dispatch"):
                self.assertFalse(prepare(cards, path))
                run.assert_not_called()
                self.assertEqual(path.read_text(), html)
                with self.assertRaises(RuntimeError):
                    verify_page(html.replace('known="1"', 'known="0"'), cards)
                cards[0].status = "降级"
                with self.assertRaises(RuntimeError):
                    prepare(cards, path)
                self.assertEqual(path.read_text(), html)
                os.environ["GITHUB_EVENT_NAME"] = "schedule"
                self.assertTrue(prepare(cards, path))
                run.assert_called_once()
