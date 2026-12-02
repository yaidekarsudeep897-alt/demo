import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import cleanup_demo_data


class CleanupDemoDataTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = os.path.join(self.temp_dir.name, "smartgram-test.db")
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.executescript("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL,
                    role TEXT NOT NULL
                );
                CREATE TABLE complaints (
                    id INTEGER PRIMARY KEY,
                    citizen_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE notification_logs (
                    id INTEGER PRIMARY KEY,
                    recipient TEXT NOT NULL
                );
                INSERT INTO users VALUES (1, 'fixture@example.test', 'citizen');
                INSERT INTO users VALUES (2, 'resident@example.org', 'citizen');
                INSERT INTO users VALUES (3, 'test-marker@resident.org', 'citizen');
                INSERT INTO complaints VALUES (1, 1);
                INSERT INTO complaints VALUES (2, 2);
                INSERT INTO notification_logs VALUES (1, 'fixture@example.test');
                INSERT INTO notification_logs VALUES (2, 'resident@example.org');
            """)
            connection.commit()
        finally:
            connection.close()

    def tearDown(self):
        self.temp_dir.cleanup()

    def table_counts(self):
        connection = sqlite3.connect(self.database_path)
        try:
            return cleanup_demo_data.table_counts(connection)
        finally:
            connection.close()

    def run_cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cleanup_demo_data.main(list(args))
        return result, output.getvalue()

    def test_analysis_only_proposes_reserved_fixture_domain(self):
        report = cleanup_demo_data.analyze_database(self.database_path)

        self.assertEqual(report["proposed_user_ids"], [1])
        self.assertEqual(report["proposed_notification_log_ids"], [1])
        self.assertEqual(
            report["proposed_deletion_counts"],
            {"complaints": 1, "notification_logs": 1, "users": 1},
        )
        self.assertEqual(self.table_counts()["users"], 3)

    def test_dry_run_writes_audit_without_modifying_database(self):
        audit_dir = os.path.join(self.temp_dir.name, "audit")
        before = self.table_counts()

        result, output = self.run_cli(
            "--dry-run",
            "--database",
            self.database_path,
            "--audit-dir",
            audit_dir,
        )

        self.assertEqual(result, 0)
        self.assertIn("Dry run only", output)
        self.assertEqual(self.table_counts(), before)
        audit_files = os.listdir(audit_dir)
        self.assertEqual(len(audit_files), 1)
        with open(os.path.join(audit_dir, audit_files[0]), encoding="utf-8") as handle:
            audit = json.load(handle)
        self.assertFalse(audit["executed"])

    def test_execute_requires_confirmation_and_creates_verified_backup(self):
        audit_dir = os.path.join(self.temp_dir.name, "audit")
        backup_dir = os.path.join(self.temp_dir.name, "backups")
        before = self.table_counts()

        with patch("builtins.input", return_value=""):
            result, output = self.run_cli(
                "--execute",
                "--database",
                self.database_path,
                "--audit-dir",
                audit_dir,
                "--backup-dir",
                backup_dir,
            )

        self.assertEqual(result, 1)
        self.assertIn("Cancelled", output)
        self.assertEqual(self.table_counts(), before)
        self.assertFalse(os.path.exists(backup_dir))

        with patch("builtins.input", return_value="DELETE 2"):
            result, output = self.run_cli(
                "--execute",
                "--database",
                self.database_path,
                "--audit-dir",
                audit_dir,
                "--backup-dir",
                backup_dir,
            )

        self.assertEqual(result, 0)
        self.assertIn("Database rows deleted: 3", output)
        after = self.table_counts()
        self.assertEqual(after["users"], 2)
        self.assertEqual(after["complaints"], 1)
        self.assertEqual(after["notification_logs"], 1)
        connection = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(),
                [],
            )
        finally:
            connection.close()

        backup_files = os.listdir(backup_dir)
        self.assertEqual(len(backup_files), 1)
        backup = sqlite3.connect(os.path.join(backup_dir, backup_files[0]))
        try:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                cleanup_demo_data.table_counts(backup),
                before,
            )
        finally:
            backup.close()

    def test_repeated_cleanup_is_safe_and_does_not_remove_uncertain_records(self):
        report = cleanup_demo_data.analyze_database(self.database_path)
        cleanup_demo_data.apply_cleanup(self.database_path, report)
        second_report = cleanup_demo_data.analyze_database(self.database_path)
        cleanup_demo_data.apply_cleanup(self.database_path, second_report)

        connection = sqlite3.connect(self.database_path)
        try:
            users = connection.execute(
                "SELECT email FROM users ORDER BY id"
            ).fetchall()
            self.assertEqual(
                users,
                [("resident@example.org",), ("test-marker@resident.org",)],
            )
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(),
                [],
            )
        finally:
            connection.close()

    def test_cleanup_rejects_reclassified_candidate_before_delete(self):
        report = cleanup_demo_data.analyze_database(self.database_path)
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "UPDATE users SET email = 'resident@example.org' WHERE id = 1"
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "no longer matches"):
            cleanup_demo_data.apply_cleanup(self.database_path, report)
        self.assertEqual(self.table_counts()["users"], 3)


if __name__ == "__main__":
    unittest.main()
