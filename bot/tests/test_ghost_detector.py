import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ghost_detector import analyze_job_posting, parse_posting_age_days, should_skip_job


class TestAutoApplyGhostGuard(unittest.TestCase):
    def test_safe_job_is_not_skipped(self):
        cfg = {"enable_ghost_detector": True, "min_trust_score": 50}
        skip, reason, res = should_skip_job(
            cfg,
            title="Backend Java Developer",
            company="PT Nusantara Digital Tbk",
            description=(
                "We are looking for a Backend Java Developer to design REST APIs with Spring Boot, "
                "write automated unit tests, and maintain PostgreSQL databases for our core systems."
            ),
            posting_age_days=5,
            auto_record=False,
        )
        self.assertFalse(skip)
        self.assertEqual(reason, "")
        self.assertGreaterEqual(res["score"], 80)

    def test_scam_job_is_skipped(self):
        cfg = {"enable_ghost_detector": True, "min_trust_score": 50}
        skip, reason, res = should_skip_job(
            cfg,
            title="Admin Data Entry",
            company="PT Maju Bersama Tbk",
            description=(
                "Gaji hingga Rp 50 juta per bulan. Wawancara via Telegram t.me/hrd_indo "
                "dan wajib transfer biaya administrasi ke rekening pribadi."
            ),
            posting_age_days=2,
            auto_record=False,
        )
        self.assertTrue(skip)
        self.assertLess(res["score"], 50)
        self.assertIn("Skor", reason)

    def test_guard_disabled_allows_all(self):
        cfg = {"enable_ghost_detector": False, "min_trust_score": 80}
        skip, _, _ = should_skip_job(
            cfg,
            title="Admin",
            company="Confidential",
            description="Transfer biaya admin ke rekening pribadi.",
            posting_age_days=60,
            auto_record=False,
        )
        self.assertFalse(skip)

    def test_parse_age_days(self):
        self.assertEqual(parse_posting_age_days("1 month ago"), 30)
        self.assertEqual(parse_posting_age_days("4 hari yang lalu"), 4)


if __name__ == "__main__":
    unittest.main()
