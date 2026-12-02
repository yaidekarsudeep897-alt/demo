import unittest
import os
import io
import tempfile
from datetime import date
from unittest.mock import patch
from app import app, valid_person_name
from config import Config
from database import init_db, seed_reference_data, get_db
from ai_service import AIProviderError, AIUnavailableError, classify_complaint_ai
from werkzeug.security import generate_password_hash

class SmartGramTestCase(unittest.TestCase):
    def setUp(self):
        self.original_database = Config.DATABASE
        self.original_upload_folder = app.config['UPLOAD_FOLDER']
        self.original_private_upload_folder = app.config['PRIVATE_UPLOAD_FOLDER']
        self.temp_dir = tempfile.TemporaryDirectory()
        Config.DATABASE = os.path.join(self.temp_dir.name, 'test.db')
        app.config['UPLOAD_FOLDER'] = os.path.join(self.temp_dir.name, 'uploads')
        app.config['PRIVATE_UPLOAD_FOLDER'] = os.path.join(self.temp_dir.name, 'private_uploads')
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        os.makedirs(app.config['PRIVATE_UPLOAD_FOLDER'], exist_ok=True)
        app.config['TESTING'] = True
        app.config['WTF_CSRF_ENABLED'] = False
        self.client = app.test_client()
        init_db()
        seed_reference_data()
        conn = get_db()
        try:
            for table in ('users', 'complaints', 'development_projects', 'schools', 'health_camps'):
                self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
        finally:
            conn.close()
        self.seed_test_data()

    def tearDown(self):
        Config.DATABASE = self.original_database
        app.config['UPLOAD_FOLDER'] = self.original_upload_folder
        app.config['PRIVATE_UPLOAD_FOLDER'] = self.original_private_upload_folder
        self.temp_dir.cleanup()

    def seed_test_data(self):
        conn = get_db()
        try:
            cursor = conn.cursor()
            panchayat_ids = {
                row['code']: row['id']
                for row in cursor.execute(
                    "SELECT id, code FROM panchayats WHERE code IN ('215148', '273085')"
                )
            }
            cursor.executemany("""
                INSERT INTO users (id, name, email, password_hash, role, panchayat_id)
                VALUES (?, ?, ?, ?, ?, ?)
            """, [
                (1, 'Test Administrator', 'admin@example.test', generate_password_hash('test-password'), 'admin', None),
                (2, 'Test Officer One', 'officer.one@example.test', generate_password_hash('test-password'), 'officer', panchayat_ids['215148']),
                (3, 'Test Officer Two', 'officer.two@example.test', generate_password_hash('test-password'), 'officer', panchayat_ids['273085']),
                (4, 'Test Citizen', 'citizen@example.test', generate_password_hash('test-password'), 'citizen', panchayat_ids['215148']),
                (5, 'Test Citizen Two', 'citizen.two@example.test', generate_password_hash('test-password'), 'citizen', panchayat_ids['273085'])
            ])
            cursor.executemany("""
                INSERT INTO complaints (
                    id, tracking_id, citizen_id, panchayat_id, category, subcategory,
                    title, description, status, urgency, assigned_officer_id, latitude, longitude
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (1, 'SG-2026-001', 4, panchayat_ids['215148'], 'Village Problems', 'Roads',
                 'Test road issue', 'Test complaint record', 'Pending', 'Medium', 2, 15.92, 75.68),
                (4, 'SG-2026-004', 5, panchayat_ids['273085'], 'Village Problems', 'Drainage',
                 'Test drainage issue', 'Test complaint in another jurisdiction', 'Assigned', 'Medium', 3, 15.93, 75.69)
            ])
            cursor.execute("""
                INSERT INTO development_projects (
                    id, panchayat_id, project_name, category, description, sanctioned_amount
                ) VALUES (1, ?, 'Test road project', 'Roads', 'A test project description', 100000)
            """, (panchayat_ids['215148'],))
            cursor.execute("""
                INSERT INTO schools (id, panchayat_id, school_name, school_type)
                VALUES (1, ?, 'Test Primary School', 'Primary')
            """, (panchayat_ids['215148'],))
            cursor.execute("""
                INSERT INTO health_camps (
                    id, panchayat_id, camp_title, camp_date, start_time, end_time,
                    venue, doctors_info, services_offered
                ) VALUES (1, ?, 'Test Health Camp', '2099-12-31', '09:00', '17:00',
                          'Test Hall', 'Test Doctor', 'General checkup')
            """, (panchayat_ids['215148'],))
            cursor.execute("""
                INSERT INTO ai_development_suggestions (
                    id, panchayat_id, suggestion_title, sector, rationale,
                    suggested_action, estimated_budget, priority_score
                ) VALUES (1, ?, 'Test suggestion', 'Roads', 'Test rationale',
                          'Repair local road', 100000, 80)
            """, (panchayat_ids['215148'],))
            conn.commit()
        finally:
            conn.close()

    def offline_complaint_payload(self, client_uuid):
        conn = get_db()
        try:
            panchayat_id = conn.execute(
                "SELECT panchayat_id FROM users WHERE id = 4"
            ).fetchone()[0]
        finally:
            conn.close()
        return {
            'client_uuid': client_uuid,
            'user_id': 4,
            'panchayat_id': panchayat_id,
            'record_type': 'complaint',
            'created_at': '2026-11-16T10:00:00.000Z',
            'category': 'Village Problems',
            'subcategory': 'Roads',
            'title': 'Offline road damage report',
            'description': 'A damaged road near the community hall needs attention.',
            'location_address': 'Community hall, Ward 2',
            'latitude': 15.92,
            'longitude': 75.68
        }

    def test_public_pages(self):
        """Test public endpoints are accessible"""
        endpoints = ['/', '/budget', '/schemes', '/schools', '/health-camps', '/track?tracking_id=SG-2026-001']
        for ep in endpoints:
            res = self.client.get(ep)
            self.assertEqual(res.status_code, 200, f"Endpoint {ep} failed with status {res.status_code}")
        self.assertEqual(self.client.get('/map').status_code, 302)
        self.assertEqual(self.client.get('/api/complaints/geojson').status_code, 302)

    def test_registration_location_cascade_and_validation(self):
        districts = self.client.get('/api/locations/districts')
        self.assertEqual(districts.status_code, 200)
        bagalkote = next(row for row in districts.get_json() if row['name'] == 'Bagalkote')

        taluks = self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': bagalkote['id']}
        )
        self.assertEqual(taluks.status_code, 200)
        badami = next(row for row in taluks.get_json() if row['name'] == 'Badami')

        gram_panchayats = self.client.get(
            '/api/locations/gram-panchayats',
            query_string={'taluk_id': badami['id']}
        )
        self.assertEqual(gram_panchayats.status_code, 200)
        adagal = next(row for row in gram_panchayats.get_json() if row['name'] == 'Adagal')

        invalid_name = self.client.post('/register', data={
            'name': 'Ramesh 2',
            'email': 'invalid.name@example.test',
            'phone': '9876543210',
            'password': 'StrongPass1',
            'confirm_password': 'StrongPass1',
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': badami['id'],
            'gram_panchayat_id': adagal['id'],
            'village_name': 'Adagal',
            'address': 'House 12, Adagal',
            'terms': 'on',
        })
        self.assertEqual(invalid_name.status_code, 302)
        conn = get_db()
        try:
            self.assertIsNone(conn.execute(
                "SELECT id FROM users WHERE email = 'invalid.name@example.test'"
            ).fetchone())
        finally:
            conn.close()

        invalid = self.client.post('/register', data={
            'name': 'New Citizen',
            'email': 'new.citizen@example.test',
            'phone': '9876543210',
            'password': 'StrongPass1',
            'confirm_password': 'StrongPass1',
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': 'taluk:not-real',
            'gram_panchayat_id': adagal['id'],
            'village_name': 'Adagal',
            'address': 'House 12, Adagal',
            'terms': 'on',
        })
        self.assertEqual(invalid.status_code, 302)
        conn = get_db()
        try:
            self.assertIsNone(conn.execute(
                "SELECT id FROM users WHERE email = 'new.citizen@example.test'"
            ).fetchone())
        finally:
            conn.close()

        valid = self.client.post('/register', data={
            'name': 'New Citizen',
            'email': 'new.citizen@example.test',
            'phone': '9876543210',
            'password': 'StrongPass1',
            'confirm_password': 'StrongPass1',
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': badami['id'],
            'gram_panchayat_id': adagal['id'],
            'village_name': 'Adagal',
            'address': 'House 12, Adagal',
            'terms': 'on',
        })
        self.assertEqual(valid.status_code, 302)
        conn = get_db()
        try:
            user = conn.execute(
                "SELECT role, panchayat_id, village_name, residential_address, state_id, "
                "district_id, taluk_id, gram_panchayat_id FROM users "
                "WHERE email = 'new.citizen@example.test'"
            ).fetchone()
            self.assertIsNotNone(user)
            self.assertEqual(user['role'], 'citizen')
            self.assertEqual(user['village_name'], 'Adagal')
            self.assertEqual(user['state_id'], 'karnataka')
            self.assertEqual(user['district_id'], bagalkote['id'])
            self.assertEqual(user['taluk_id'], badami['id'])
            self.assertEqual(user['gram_panchayat_id'], adagal['id'])
            self.assertEqual(
                user['panchayat_id'],
                conn.execute(
                    "SELECT id FROM panchayats WHERE code = ("
                    "SELECT lgd_code FROM gram_panchayats WHERE id = ?)",
                    (adagal['id'],)
                ).fetchone()['id']
            )
        finally:
            conn.close()

    def test_location_apis_cover_existing_karnataka_directory(self):
        states = self.client.get('/api/locations/states')
        self.assertEqual(states.status_code, 200)
        self.assertEqual([row['id'] for row in states.get_json()], ['karnataka'])

        districts_response = self.client.get('/api/locations/districts')
        self.assertEqual(districts_response.status_code, 200)
        districts = districts_response.get_json()
        self.assertEqual(len(districts), 31)
        self.assertEqual(len({row['id'] for row in districts}), 31)

        taluk_count = 0
        gram_panchayat_count = 0
        for district in districts:
            response = self.client.get(
                '/api/locations/taluks',
                query_string={'district_id': district['id']}
            )
            self.assertEqual(response.status_code, 200)
            taluks = response.get_json()
            taluk_count += len(taluks)
            for taluk in taluks:
                response = self.client.get(
                    '/api/locations/gram-panchayats',
                    query_string={'taluk_id': taluk['id']}
                )
                self.assertEqual(response.status_code, 200)
                gram_panchayats = response.get_json()
                self.assertTrue(all(row['panchayat_id'] for row in gram_panchayats))
                gram_panchayat_count += len(gram_panchayats)

        self.assertEqual(taluk_count, 239)
        self.assertEqual(gram_panchayat_count, 5949)

    def test_location_api_rejects_missing_and_unknown_parent_ids(self):
        self.assertEqual(
            self.client.get('/api/locations/districts?state_id=').status_code,
            400
        )
        for path in ('/api/locations/taluks', '/api/locations/gram-panchayats'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 400)
                self.assertIsInstance(response.get_json()['error'], str)

        self.assertEqual(
            self.client.get('/api/locations/districts?state_id=unknown').status_code,
            404
        )
        self.assertEqual(
            self.client.get('/api/locations/taluks?district_id=unknown').status_code,
            404
        )
        self.assertEqual(
            self.client.get('/api/locations/gram-panchayats?taluk_id=unknown').status_code,
            404
        )

    def test_location_api_returns_empty_list_for_taluk_without_active_panchayats(self):
        district = next(row for row in self.client.get(
            '/api/locations/districts'
        ).get_json() if row['name'] == 'Bagalkote')
        taluk = next(row for row in self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': district['id']}
        ).get_json() if row['name'] == 'Badami')
        conn = get_db()
        try:
            conn.execute(
                "UPDATE gram_panchayats SET active = 0 WHERE taluk_id = ?",
                (taluk['id'],)
            )
            conn.commit()
        finally:
            conn.close()
        response = self.client.get(
            '/api/locations/gram-panchayats',
            query_string={'taluk_id': taluk['id']}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [])

    def test_location_filter_rejects_mismatched_district_and_taluk(self):
        districts = self.client.get('/api/locations/districts').get_json()
        bagalkote = next(row for row in districts if row['name'] == 'Bagalkote')
        other_district = next(row for row in districts if row['id'] != bagalkote['id'])
        other_taluk = self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': other_district['id']}
        ).get_json()[0]

        response = self.client.get('/schools', query_string={
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': other_taluk['id']
        })
        self.assertEqual(response.status_code, 400)

        badami = next(row for row in self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': bagalkote['id']}
        ).get_json() if row['name'] == 'Badami')
        other_bagalkote_taluk = next(row for row in self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': bagalkote['id']}
        ).get_json() if row['id'] != badami['id'])
        other_gp = self.client.get(
            '/api/locations/gram-panchayats',
            query_string={'taluk_id': other_bagalkote_taluk['id']}
        ).get_json()[0]
        mismatch_query = {
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': badami['id'],
            'gram_panchayat_id': other_gp['id']
        }
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        for path in ('/map', '/budget', '/schools', '/health-camps'):
            with self.subTest(path=path):
                self.assertEqual(
                    self.client.get(path, query_string=mismatch_query).status_code,
                    400
                )

    def test_admin_cannot_create_records_with_mismatched_panchayat_chain(self):
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        self.assertEqual(self.client.get('/admin/officers').status_code, 200)
        self.assertEqual(self.client.get('/admin/projects').status_code, 200)
        bagalkote = next(row for row in self.client.get(
            '/api/locations/districts'
        ).get_json() if row['name'] == 'Bagalkote')
        taluks = self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': bagalkote['id']}
        ).get_json()
        badami = next(row for row in taluks if row['name'] == 'Badami')
        other_taluk = next(row for row in taluks if row['id'] != badami['id'])
        other_gp = self.client.get(
            '/api/locations/gram-panchayats',
            query_string={'taluk_id': other_taluk['id']}
        ).get_json()[0]
        location_fields = {
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': badami['id'],
            'gram_panchayat_id': other_gp['id'],
            'panchayat_id': other_gp['panchayat_id']
        }

        officer_response = self.client.post('/admin/officers', data={
            **location_fields,
            'name': 'Invalid Officer',
            'email': 'invalid.officer@example.test',
            'phone': '9876543210',
            'password': 'StrongPass1'
        })
        project_response = self.client.post('/admin/projects', data={
            **location_fields,
            'project_name': 'Invalid Project',
            'category': 'Roads',
            'description': 'Should not be inserted',
            'sanctioned_amount': '100000'
        })
        self.assertEqual(officer_response.status_code, 302)
        self.assertEqual(project_response.status_code, 302)
        conn = get_db()
        try:
            self.assertIsNone(conn.execute(
                "SELECT id FROM users WHERE email = 'invalid.officer@example.test'"
            ).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM development_projects WHERE project_name = 'Invalid Project'"
            ).fetchone())
        finally:
            conn.close()

    def test_admin_project_starts_as_draft_and_requires_approval_amount(self):
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        district = next(
            row for row in self.client.get('/api/locations/districts').get_json()
            if row['name'] == 'Bagalkote'
        )
        taluk = next(
            row for row in self.client.get(
                '/api/locations/taluks',
                query_string={'district_id': district['id']}
            ).get_json() if row['name'] == 'Badami'
        )
        panchayat = next(
            row for row in self.client.get(
                '/api/locations/gram-panchayats',
                query_string={'taluk_id': taluk['id']}
            ).get_json() if row['name'] == 'Adagal'
        )
        location = {
            'state_id': 'karnataka',
            'district_id': district['id'],
            'taluk_id': taluk['id'],
            'gram_panchayat_id': panchayat['id'],
            'panchayat_id': panchayat['panchayat_id']
        }
        invalid_budget = self.client.post('/admin/projects', data={
            **location,
            'project_name': 'Non-finite budget project',
            'category': 'Roads',
            'description': 'This invalid estimate must not be stored',
            'estimated_amount': 'nan'
        })
        self.assertEqual(invalid_budget.status_code, 302)
        conn = get_db()
        try:
            self.assertIsNone(conn.execute("""
                SELECT id FROM development_projects
                WHERE project_name = 'Non-finite budget project'
            """).fetchone())
        finally:
            conn.close()
        response = self.client.post('/admin/projects', data={
            **location,
            'project_name': 'Test draft project',
            'category': 'Roads',
            'description': 'Recorded scope for test project',
            'estimated_amount': '25000'
        })
        self.assertEqual(response.status_code, 302)
        conn = get_db()
        try:
            project = conn.execute("""
                SELECT id, workflow_status, sanctioned_amount, estimated_amount
                FROM development_projects WHERE project_name = 'Test draft project'
            """).fetchone()
            self.assertEqual(project['workflow_status'], 'Draft')
            self.assertEqual(project['sanctioned_amount'], 0)
            self.assertEqual(project['estimated_amount'], 25000)
        finally:
            conn.close()
        self.assertEqual(self.client.get('/admin/projects').status_code, 200)
        self.assertEqual(
            self.client.get(f"/admin/projects/{project['id']}/edit").status_code,
            200
        )

        self.client.post(
            f"/admin/projects/{project['id']}/workflow",
            data={'workflow_status': 'Submitted for approval'}
        )
        missing_amount = self.client.post(
            f"/admin/projects/{project['id']}/workflow",
            data={'workflow_status': 'Approved', 'approved_amount': 'nan'}
        )
        self.assertEqual(missing_amount.status_code, 302)
        conn = get_db()
        try:
            current = conn.execute(
                "SELECT workflow_status FROM development_projects WHERE id = ?",
                (project['id'],)
            ).fetchone()
            self.assertEqual(current['workflow_status'], 'Submitted for approval')
        finally:
            conn.close()
        self.client.post(
            f"/admin/projects/{project['id']}/workflow",
            data={
                'workflow_status': 'Approved',
                'approved_amount': '24000'
            }
        )
        conn = get_db()
        try:
            current = conn.execute("""
                SELECT workflow_status, status, sanctioned_amount, approved_by_user_id
                FROM development_projects WHERE id = ?
            """, (project['id'],)).fetchone()
            self.assertEqual(current['workflow_status'], 'Approved')
            self.assertEqual(current['status'], 'Approved')
            self.assertEqual(current['sanctioned_amount'], 24000)
            self.assertEqual(current['approved_by_user_id'], 1)
            self.assertGreater(
                conn.execute("""
                    SELECT COUNT(*) FROM project_status_events WHERE project_id = ?
                """, (project['id'],)).fetchone()[0],
                1
            )
            self.assertGreater(
                conn.execute("""
                    SELECT COUNT(*) FROM audit_logs
                    WHERE target_type = 'project' AND target_id = ?
                """, (str(project['id']),)).fetchone()[0],
                1
            )
        finally:
            conn.close()

    def test_management_migration_is_repeatable_and_preserves_records(self):
        conn = get_db()
        try:
            before = {
                table: conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                for table in ('states', 'districts', 'taluks', 'gram_panchayats',
                              'users', 'complaints', 'development_projects')
            }
        finally:
            conn.close()
        init_db()
        conn = get_db()
        try:
            after = {
                table: conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                for table in before
            }
            self.assertEqual(after, before)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            tables = {
                row['name'] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertTrue({
                'audit_logs', 'project_inspection_schedules',
                'project_status_events'
            }.issubset(tables))
        finally:
            conn.close()

    def test_admin_creates_and_deactivates_officer_without_exposing_password(self):
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        district = next(
            row for row in self.client.get('/api/locations/districts').get_json()
            if row['name'] == 'Bagalkote'
        )
        taluk = next(
            row for row in self.client.get(
                '/api/locations/taluks',
                query_string={'district_id': district['id']}
            ).get_json() if row['name'] == 'Badami'
        )
        panchayat = next(
            row for row in self.client.get(
                '/api/locations/gram-panchayats',
                query_string={'taluk_id': taluk['id']}
            ).get_json() if row['name'] == 'Adagal'
        )
        response = self.client.post('/admin/officers', data={
            'state_id': 'karnataka',
            'district_id': district['id'],
            'taluk_id': taluk['id'],
            'gram_panchayat_id': panchayat['id'],
            'panchayat_id': panchayat['panchayat_id'],
            'name': 'Field Officer Alpha',
            'email': 'field.officer.alpha@example.test',
            'phone': '9876543210',
            'password': 'Phase6Test9'
        })
        self.assertEqual(response.status_code, 302)
        conn = get_db()
        try:
            officer = conn.execute("""
                SELECT id, password_hash, role, panchayat_id
                FROM users WHERE email = 'field.officer.alpha@example.test'
            """).fetchone()
            self.assertEqual(officer['role'], 'officer')
            self.assertEqual(officer['panchayat_id'], panchayat['panchayat_id'])
            self.assertNotEqual(officer['password_hash'], 'Phase6Test9')
            self.assertNotIn(
                'Phase6Test9',
                conn.execute("""
                    SELECT COALESCE(previous_values, '') || COALESCE(new_values, '')
                    FROM audit_logs WHERE target_id = ?
                """, (str(officer['id']),)).fetchone()[0]
            )
        finally:
            conn.close()
        listing = self.client.get('/admin/officers')
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn(b'Phase6Test9', listing.data)
        officer_client = app.test_client()
        officer_client.post('/login', data={
            'email': 'field.officer.alpha@example.test',
            'password': 'Phase6Test9'
        })
        reset = self.client.post(
            f"/admin/officers/{officer['id']}/reset-password",
            data={'password': 'NewPhase6Test10'}
        )
        self.assertEqual(reset.status_code, 302)
        self.assertEqual(officer_client.get('/officer/dashboard').status_code, 302)
        old_password_login = officer_client.post('/login', data={
            'email': 'field.officer.alpha@example.test',
            'password': 'Phase6Test9'
        })
        self.assertEqual(old_password_login.status_code, 200)
        new_password_login = officer_client.post('/login', data={
            'email': 'field.officer.alpha@example.test',
            'password': 'NewPhase6Test10'
        })
        self.assertEqual(new_password_login.status_code, 302)
        self.client.post(
            f"/admin/officers/{officer['id']}/status",
            data={'account_status': 'inactive'}
        )
        self.client.post('/logout')
        login = self.client.post('/login', data={
            'email': 'field.officer.alpha@example.test',
            'password': 'NewPhase6Test10',
            'csrf_token': ''
        }, follow_redirects=True)
        self.assertIn(b'account is inactive', login.data.lower())

    def test_inspection_schedule_enforces_officer_panchayat(self):
        self.client.post('/login', data={
            'email': 'officer.two@example.test',
            'password': 'test-password'
        })
        response = self.client.get('/projects/1/inspections/schedule')
        self.assertEqual(response.status_code, 404)

        response = self.client.post('/officer/inspections', data={
            'project_id': 1,
            'stage': 'Inspection',
            'quality_score': 3,
            'remarks': 'Attempt to complete an unassigned schedule',
            'inspection_date': '2026-12-02',
            'schedule_id': 999
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"does not belong to your Gram Panchayat", response.data)

    def test_scheduled_inspection_is_completed_by_assigned_officer(self):
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        scheduled_for = date.today().isoformat()
        response = self.client.post('/projects/1/inspections/schedule', data={
            'inspector_user_id': 2,
            'scheduled_for': scheduled_for,
            'notes': 'Inspect the recorded road works'
        })
        self.assertEqual(response.status_code, 302)
        conn = get_db()
        try:
            schedule_id = conn.execute("""
                SELECT id FROM project_inspection_schedules
                WHERE project_id = 1 AND inspector_user_id = 2 AND status = 'Scheduled'
            """).fetchone()['id']
        finally:
            conn.close()
        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        })
        response = self.client.get(
            '/officer/inspections',
            query_string={'schedule_id': schedule_id}
        )
        self.assertEqual(response.status_code, 200)
        recorded = self.client.post('/officer/inspections', data={
            'project_id': 1,
            'schedule_id': schedule_id,
            'inspection_date': date.today().isoformat(),
            'stage': 'Inspection',
            'quality_score': 4,
            'remarks': 'Observed and recorded on the scheduled inspection.'
        }, follow_redirects=True)
        self.assertEqual(recorded.status_code, 200)
        self.assertIn(b"recorded successfully", recorded.data)
        conn = get_db()
        try:
            schedule = conn.execute("""
                SELECT status, completed_inspection_id
                FROM project_inspection_schedules WHERE id = ?
            """, (schedule_id,)).fetchone()
            self.assertEqual(schedule['status'], 'Completed')
            self.assertIsNotNone(schedule['completed_inspection_id'])
        finally:
            conn.close()

    def test_admin_complaint_assignment_validates_panchayat_and_records_history(self):
        conn = get_db()
        try:
            conn.execute(
                "UPDATE complaints SET assigned_officer_id = NULL WHERE id = 1"
            )
            conn.commit()
        finally:
            conn.close()
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        self.assertEqual(self.client.get('/admin/complaints').status_code, 200)
        invalid = self.client.post('/admin/complaints', data={
            'complaint_id': 1,
            'officer_id': 3
        })
        self.assertEqual(invalid.status_code, 302)
        conn = get_db()
        try:
            self.assertIsNone(conn.execute(
                "SELECT assigned_officer_id FROM complaints WHERE id = 1"
            ).fetchone()[0])
        finally:
            conn.close()

        valid = self.client.post('/admin/complaints', data={
            'complaint_id': 1,
            'officer_id': 2
        })
        self.assertEqual(valid.status_code, 302)
        conn = get_db()
        try:
            complaint = conn.execute(
                "SELECT status, assigned_officer_id FROM complaints WHERE id = 1"
            ).fetchone()
            self.assertEqual(complaint['status'], 'Assigned')
            self.assertEqual(complaint['assigned_officer_id'], 2)
            self.assertEqual(conn.execute("""
                SELECT COUNT(*) FROM complaint_logs
                WHERE complaint_id = 1 AND new_assigned_officer_id = 2
            """).fetchone()[0], 1)
            self.assertEqual(conn.execute("""
                SELECT COUNT(*) FROM notifications
                WHERE user_id = 2 AND title LIKE 'Complaint assigned:%'
            """).fetchone()[0], 1)
        finally:
            conn.close()

    def test_citizen_cannot_submit_complaint_for_another_panchayat(self):
        login = self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        self.assertEqual(login.status_code, 302)
        complaint_form = self.client.get('/citizen/submit-complaint')
        self.assertEqual(complaint_form.status_code, 200)
        self.assertIn(b'class="location-readonly"', complaint_form.data)
        self.assertNotIn(b'data-location-selector', complaint_form.data)

        districts = self.client.get('/api/locations/districts').get_json()
        bagalkote = next(row for row in districts if row['name'] == 'Bagalkote')
        taluks = self.client.get(
            '/api/locations/taluks',
            query_string={'district_id': bagalkote['id']}
        ).get_json()
        badami = next(row for row in taluks if row['name'] == 'Badami')
        other_taluk = next(row for row in taluks if row['id'] != badami['id'])
        other_gp = self.client.get(
            '/api/locations/gram-panchayats',
            query_string={'taluk_id': other_taluk['id']}
        ).get_json()[0]

        response = self.client.post('/citizen/submit-complaint', data={
            'state_id': 'karnataka',
            'district_id': bagalkote['id'],
            'taluk_id': other_taluk['id'],
            'gram_panchayat_id': other_gp['id'],
            'panchayat_id': other_gp['panchayat_id'],
            'category': 'Village Problems',
            'title': 'Invalid jurisdiction test',
            'description': 'Should not be accepted',
        })
        self.assertEqual(response.status_code, 302)
        conn = get_db()
        try:
            self.assertIsNone(conn.execute(
                "SELECT id FROM complaints WHERE title = 'Invalid jurisdiction test'"
            ).fetchone())
        finally:
            conn.close()

    def test_registration_full_name_validation(self):
        self.assertTrue(valid_person_name('Ramesh Kumar'))
        self.assertTrue(valid_person_name('ರಮೇಶ್ ಕುಮಾರ್'))
        self.assertTrue(valid_person_name("Mary-Jane O'Neil"))
        for invalid_name in ('Ramesh 2', '12345', 'A', 'Ramesh@Kumar', ' Ramesh'):
            with self.subTest(name=invalid_name):
                self.assertFalse(valid_person_name(invalid_name))

    def test_pwa_public_shell(self):
        offline = self.client.get('/offline')
        try:
            self.assertEqual(offline.status_code, 200)
            self.assertIn(b'Offline Workspace', offline.data)
        finally:
            offline.close()

        service_worker = self.client.get('/service-worker.js')
        try:
            self.assertEqual(service_worker.status_code, 200)
            self.assertEqual(service_worker.headers['Service-Worker-Allowed'], '/')
            self.assertIn(b'caches.match("/offline")', service_worker.data)
            self.assertIn(b'/static/js/location-selector.js', service_worker.data)
            self.assertIn(b'/static/css/location-selector.css', service_worker.data)
        finally:
            service_worker.close()

        manifest = self.client.get('/static/manifest.json')
        try:
            self.assertEqual(manifest.status_code, 200)
            self.assertEqual(manifest.get_json()['display'], 'standalone')
        finally:
            manifest.close()

    def test_offline_migration_preserves_existing_complaints(self):
        conn = get_db()
        try:
            before = conn.execute(
                "SELECT id, tracking_id, title FROM complaints ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

        init_db()

        conn = get_db()
        try:
            after = conn.execute(
                "SELECT id, tracking_id, title FROM complaints ORDER BY id"
            ).fetchall()
            tables = {
                row['name'] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertEqual([tuple(row) for row in after], [tuple(row) for row in before])
            self.assertIn('offline_sync_records', tables)
            self.assertIn('complaint_attachments', tables)
        finally:
            conn.close()

        for icon in ('icon-192.png', 'icon-512.png'):
            response = self.client.get(f'/static/icons/{icon}')
            try:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.data.startswith(b'\x89PNG\r\n\x1a\n'))
            finally:
                response.close()

    def test_login_page_has_no_demo_credentials(self):
        response = self.client.get('/login')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'Demo Accounts', response.data)
        self.assertNotIn(b'admin123', response.data)

    def test_karnataka_panchayat_directory(self):
        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM panchayats")
            self.assertEqual(cursor.fetchone()[0], 5949)
            cursor.execute("SELECT COUNT(*) FROM panchayats WHERE state != 'Karnataka'")
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute("SELECT name, district, block FROM panchayats WHERE code = '215148'")
            self.assertEqual(tuple(cursor.fetchone()), ('Adagal', 'Bagalkote', 'Badami'))
        finally:
            conn.close()

    def test_ai_classification_validates_gemini_output_and_redacts_contact_details(self):
        """Only validated Gemini responses are returned; prompts redact common identifiers."""
        response = {
            'category': 'Village Problems',
            'subcategory': 'Streetlights',
            'responsible_department': 'Electricity',
            'urgency': 'High',
            'priority_score': 80,
            'confidence': 0.82,
            'problem_summary': 'Street lighting issue was reported.',
            'priority_explanation': 'The report describes a potential public-safety concern.',
            'risk_factors': ['Reported darkness may affect road users.']
        }
        with patch(
            'ai_service._generate_json',
            return_value=(response, {'model': 'gemini-test', 'total_tokens': 20})
        ) as generate:
            result = classify_complaint_ai(
                'Street light out',
                'Call 9876543210 or write citizen@example.test about the lane.'
            )
        self.assertEqual(result['source'], 'Gemini')
        self.assertEqual(result['subcategory'], 'Streetlights')
        prompt = generate.call_args.args[0]
        self.assertNotIn('9876543210', prompt)
        self.assertNotIn('citizen@example.test', prompt)

        invalid = dict(response, priority_score=101)
        with patch(
            'ai_service._generate_json',
            return_value=(invalid, {'model': 'gemini-test', 'total_tokens': 20})
        ):
            with self.assertRaises(AIProviderError):
                classify_complaint_ai('Street light out', 'A report.')

    def test_ai_classification_is_unavailable_without_key(self):
        previous_key = Config.GEMINI_API_KEY
        Config.GEMINI_API_KEY = ''
        try:
            with self.assertRaises(AIUnavailableError):
                classify_complaint_ai('Street light out', 'A report.')
        finally:
            Config.GEMINI_API_KEY = previous_key

    def test_api_classify_endpoint(self):
        """The preview requires consent and returns only a mocked Gemini result."""
        with patch('app.classify_complaint_ai') as classify:
            denied = self.client.post('/api/classify', json={
                'title': 'Street light dark',
                'description': 'A street lamp is out.'
            })
            self.assertEqual(denied.status_code, 400)
            classify.assert_not_called()

            classify.return_value = {
                'status': 'complete', 'category': 'Village Problems',
                'subcategory': 'Streetlights', 'urgency': 'Medium',
                'priority_score': 55, 'confidence': 0.7,
                'problem_summary': 'A street lamp is out.',
                'priority_explanation': 'The recorded issue needs review.',
                'risk_factors': [], 'source': 'Gemini',
                'model': 'gemini-test', 'total_tokens': 10
            }
            res = self.client.post('/api/classify', json={
                'title': 'Street light dark',
                'description': 'Entire lane is dark at night.',
                'consent': True
            })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["subcategory"], "Streetlights")

    def test_scheme_eligibility_checker(self):
        """Test scheme eligibility calculation"""
        res = self.client.post('/schemes/check', json={
            "age": 42,
            "gender": "Male",
            "occupation": "Farmer",
            "annual_income": 120000,
            "landholding": "Marginal (< 1 hectare)",
            "housing": "Kutcha"
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(len(data['eligible']) > 0)
        scheme_names = [s['scheme_name'] for s in data['eligible']]
        self.assertTrue(any('PM-KISAN' in name for name in scheme_names))
        self.assertEqual(data['eligible'][0]['source'], None)
        self.assertEqual(data['eligible'][0]['verified_at'], None)
        page = self.client.get('/schemes?q=PM-KISAN')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'Source and last verification date: not recorded', page.data)
        self.assertNotIn(b'value="38"', page.data)

    def test_scheme_gemini_explanation_is_opt_in_and_profile_minimized(self):
        payload = {
            'age': 42, 'gender': 'Male', 'occupation': 'Farmer',
            'annual_income': 120000, 'landholding': 'Marginal (< 1 hectare)',
            'housing': 'Kutcha'
        }
        with patch('app.explain_scheme_matches') as explain:
            local_only = self.client.post('/schemes/check', json=payload)
            self.assertEqual(local_only.status_code, 200)
            self.assertEqual(local_only.get_json()['ai_explanation_status'], 'not_requested')
            explain.assert_not_called()

            explain.return_value = {
                'explanations': {}, 'model': 'gemini-test', 'total_tokens': 10
            }
            consented = self.client.post(
                '/schemes/check', json=dict(payload, gemini_consent=True)
            )
        self.assertEqual(consented.status_code, 200)
        self.assertEqual(consented.get_json()['ai_explanation_status'], 'complete')
        sent_summary = explain.call_args.args[0]
        self.assertNotIn('Farmer', str(sent_summary))
        self.assertNotIn('120000', str(sent_summary))
        self.assertNotIn('Male', str(sent_summary))

    def test_officer_assistant_only_receives_aggregate_topics_and_scoped_facts(self):
        self.client.post('/login', data={
            'email': 'officer.one@example.test', 'password': 'test-password'
        })
        result = {
            'answer': 'Recorded aggregate facts are available for review.',
            'evidence': [], 'limitations': 'No individual records were used.',
            'source': 'Gemini', 'model': 'gemini-test', 'total_tokens': 15
        }
        with patch('app.answer_officer_question', return_value=result) as answer:
            response = self.client.post('/api/officer/ai-assistant', json={
                'question': 'What did citizen Jane Example report about complaints?'
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(answer.call_args.args[0], ['complaints'])
        self.assertNotIn('Jane Example', str(answer.call_args.args))
        conn = get_db()
        try:
            expected_panchayat_id = conn.execute(
                "SELECT id FROM panchayats WHERE code = '215148'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(answer.call_args.args[1]['panchayat_id'], expected_panchayat_id)

    def test_officer_ai_dashboard_is_panchayat_scoped(self):
        self.client.post('/login', data={
            'email': 'officer.one@example.test', 'password': 'test-password'
        })
        with patch('app.generate_development_recommendations', return_value={
            'status': 'complete',
            'recommendations': [{
                'title': 'Scoped recommendation title',
                'problem': 'A recorded concern.',
                'suggested_action': 'Review the recorded concern.',
                'expected_public_benefit': 'Support local planning.',
                'urgency': 'Medium', 'confidence': 0.7,
                'evidence': [{'evidence_key': 'test-fact', 'count': 1}],
                'limitations': 'Human review required.',
                'resource_requirements': None
            }],
            'model': 'gemini-test', 'total_tokens': 10
        }):
            self.client.post('/officer/ai-suggestions/generate', follow_redirects=True)
        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'officer.two@example.test', 'password': 'test-password'
        })
        response = self.client.get('/officer/ai-intelligence')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'Scoped recommendation title', response.data)
        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'admin@example.test', 'password': 'test-password'
        })
        admin_dashboard = self.client.get('/admin/ai-intelligence')
        self.assertEqual(admin_dashboard.status_code, 200)
        self.assertIn(b'Scoped recommendation title', admin_dashboard.data)
        conn = get_db()
        try:
            district_id = conn.execute("""
                SELECT d.id
                FROM panchayats p
                JOIN gram_panchayats gp ON gp.lgd_code = p.code
                JOIN taluks t ON t.id = gp.taluk_id
                JOIN districts d ON d.id = t.district_id
                WHERE p.code = '215148'
            """).fetchone()[0]
        finally:
            conn.close()
        filtered_dashboard = self.client.get(
            '/admin/ai-intelligence?district_id=' + str(district_id)
        )
        self.assertEqual(filtered_dashboard.status_code, 200)
        self.assertIn(b'Scoped recommendation title', filtered_dashboard.data)

    def test_officer_classification_correction_is_validated_and_audited(self):
        self.client.post('/login', data={
            'email': 'officer.one@example.test', 'password': 'test-password'
        })
        invalid = self.client.post(
            '/officer/complaint/1/classification',
            data={
                'category': 'School Problems', 'subcategory': 'Roads',
                'correction_reason': 'The category does not match.'
            },
            follow_redirects=True
        )
        self.assertIn(b'Choose a valid category', invalid.data)
        valid = self.client.post(
            '/officer/complaint/1/classification',
            data={
                'category': 'School Problems', 'subcategory': 'Midday Meal',
                'correction_reason': 'Officer verified the issue concerns a school meal.'
            },
            follow_redirects=True
        )
        self.assertEqual(valid.status_code, 200)
        conn = get_db()
        try:
            complaint = conn.execute(
                'SELECT category, subcategory FROM complaints WHERE id = 1'
            ).fetchone()
            self.assertEqual(tuple(complaint), ('School Problems', 'Midday Meal'))
            audit = conn.execute("""
                SELECT action, new_values FROM audit_logs
                WHERE target_type = 'complaint' AND target_id = '1'
                ORDER BY id DESC LIMIT 1
            """).fetchone()
            self.assertEqual(audit['action'], 'complaint.classification_corrected')
            self.assertIn('verified', audit['new_values'])
        finally:
            conn.close()

    def test_officer_priority_override_requires_a_reason(self):
        self.client.post('/login', data={
            'email': 'officer.one@example.test', 'password': 'test-password'
        })
        rejected = self.client.post(
            '/officer/complaint/1',
            data={'status': 'Pending', 'urgency': 'High'},
            follow_redirects=True
        )
        self.assertIn(b'Provide a reason when changing', rejected.data)
        accepted = self.client.post(
            '/officer/complaint/1',
            data={
                'status': 'Pending', 'urgency': 'High',
                'priority_override_reason': 'Field inspection confirmed the hazard.'
            },
            follow_redirects=True
        )
        self.assertEqual(accepted.status_code, 200)
        conn = get_db()
        try:
            complaint = conn.execute(
                'SELECT urgency, urgency_source FROM complaints WHERE id = 1'
            ).fetchone()
            self.assertEqual(tuple(complaint), ('High', 'Officer'))
            log = conn.execute("""
                SELECT notes FROM complaint_logs
                WHERE complaint_id = 1 ORDER BY id DESC LIMIT 1
            """).fetchone()
            self.assertIn('Field inspection confirmed the hazard.', log['notes'])
        finally:
            conn.close()

    def test_complaint_image_analysis_requires_owner_consent(self):
        stored_filename = 'test-complaint.jpg'
        image_path = os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], stored_filename)
        with open(image_path, 'wb') as image_file:
            image_file.write(b'\xff\xd8\xfftest-image')
        conn = get_db()
        try:
            conn.execute(
                'UPDATE complaints SET photo_url = ? WHERE id = 1',
                (stored_filename,)
            )
            conn.commit()
        finally:
            conn.close()

        self.client.post('/login', data={
            'email': 'citizen@example.test', 'password': 'test-password'
        })
        with patch('app.inspect_infrastructure_image') as inspect_image:
            no_consent = self.client.post(
                '/complaint/1/ai-image-analysis',
                data={'consent': 'false'},
                follow_redirects=True
            )
            self.assertIn(b'Explicit consent is required', no_consent.data)
            inspect_image.assert_not_called()

            inspect_image.return_value = {
                'visible_observations': ['A damaged road surface is visible.'],
                'potential_safety_concerns': ['The surface may be uneven.'],
                'possible_service_area': 'Roads', 'confidence': 0.7,
                'limitations': ['A field inspection is required.'],
                'human_review_required': True, 'source': 'Gemini',
                'model': 'gemini-test', 'total_tokens': 10
            }
            response = self.client.post(
                '/complaint/1/ai-image-analysis',
                data={'consent': 'true'},
                follow_redirects=True
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'A damaged road surface is visible.', response.data)
        inspect_image.assert_called_once()

    def test_citizen_login_and_complaint_flow(self):
        """Test Citizen login, submission, and viewing"""
        # Login
        login_res = self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        }, follow_redirects=True)
        self.assertEqual(login_res.status_code, 200)

        # Submit Complaint
        submit_res = self.client.post('/citizen/submit-complaint', data={
            'panchayat_id': 1,
            'category': 'Village Problems',
            'subcategory': 'Roads',
            'title': 'Pothole on Market Road',
            'description': 'Large pothole causing accidents near temple turn',
            'location_address': 'Near Temple, Ward 2',
            'latitude': 25.2820,
            'longitude': 82.9740,
            'voice_recorded': 'false'
        }, follow_redirects=True)
        self.assertEqual(submit_res.status_code, 200)
        self.assertIn(b"Complaint submitted successfully", submit_res.data)

    def test_citizen_dashboard_uses_owned_database_records(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        response = self.client.get('/citizen/dashboard')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Test road issue', response.data)
        self.assertIn(b'Test Health Camp', response.data)
        self.assertIn(b'>1</div>', response.data)

    def test_citizen_profile_validates_location_and_changes_password(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        self.assertEqual(self.client.get('/citizen/profile').status_code, 200)
        conn = get_db()
        try:
            location = conn.execute("""
                SELECT s.id AS state_id, d.id AS district_id, t.id AS taluk_id,
                       gp.id AS gram_panchayat_id
                FROM gram_panchayats gp
                JOIN taluks t ON t.id = gp.taluk_id
                JOIN districts d ON d.id = t.district_id
                JOIN states s ON s.id = d.state_id
                WHERE gp.lgd_code = '215148'
            """).fetchone()
        finally:
            conn.close()
        profile = {
            'name': 'Test Citizen',
            'email': 'citizen.updated@example.test',
            'phone': '9876543210',
            'state_id': location['state_id'],
            'district_id': location['district_id'],
            'taluk_id': location['taluk_id'],
            'gram_panchayat_id': location['gram_panchayat_id'],
            'village_name': 'Adagal',
            'address': 'Main village road',
            'role': 'admin',
            'panchayat_id': 999999
        }
        response = self.client.post('/citizen/profile', data=profile)
        self.assertEqual(response.status_code, 302)

        conn = get_db()
        try:
            user = conn.execute("SELECT role, panchayat_id, email FROM users WHERE id = 4").fetchone()
            self.assertEqual(user['role'], 'citizen')
            self.assertEqual(user['panchayat_id'], 1)
            self.assertEqual(user['email'], 'citizen.updated@example.test')
        finally:
            conn.close()

        password_response = self.client.post('/citizen/profile/password', data={
            'current_password': 'test-password',
            'new_password': 'ChangedPass123',
            'confirm_password': 'ChangedPass123'
        })
        self.assertEqual(password_response.status_code, 302)
        self.assertEqual(self.client.get('/citizen/profile').status_code, 200)
        self.client.post('/logout')
        login = self.client.post('/login', data={
            'email': 'citizen.updated@example.test',
            'password': 'ChangedPass123'
        })
        self.assertEqual(login.status_code, 302)

    def test_notifications_are_owned_and_get_does_not_mark_read(self):
        conn = get_db()
        try:
            conn.executemany("""
                INSERT INTO notifications (id, user_id, title, message)
                VALUES (?, ?, 'Test notification', 'Recorded test message')
            """, [(1, 4), (2, 5)])
            conn.commit()
        finally:
            conn.close()
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        response = self.client.get('/notifications')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Mark read', response.data)
        self.assertEqual(self.client.post('/notifications/2/read').status_code, 404)
        self.assertEqual(self.client.post('/notifications/1/read').status_code, 302)
        conn = get_db()
        try:
            self.assertEqual(conn.execute(
                "SELECT is_read FROM notifications WHERE id = 1"
            ).fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT is_read FROM notifications WHERE id = 2"
            ).fetchone()[0], 0)
        finally:
            conn.close()

    def test_health_registration_duplicate_capacity_and_cancellation(self):
        conn = get_db()
        try:
            conn.execute("UPDATE health_camps SET max_registrations = 1 WHERE id = 1")
            conn.commit()
        finally:
            conn.close()
        registration = {
            'patient_name': 'Ramesh Sharma',
            'patient_age': 55,
            'patient_gender': 'Male',
            'contact_number': '9876543210',
            'medical_concerns': 'Blood pressure screening'
        }
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        first = self.client.post('/health-camp/1/register', data=registration, follow_redirects=True)
        self.assertIn(b'Registration successful', first.data)
        duplicate = self.client.post('/health-camp/1/register', data=registration, follow_redirects=True)
        self.assertIn(b'already have an active registration', duplicate.data)

        conn = get_db()
        try:
            registration_id = conn.execute(
                "SELECT id FROM health_camp_registrations WHERE camp_id = 1 AND citizen_id = 4"
            ).fetchone()[0]
        finally:
            conn.close()

        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'citizen.two@example.test',
            'password': 'test-password'
        })
        full = self.client.post('/health-camp/1/register', data=registration, follow_redirects=True)
        self.assertIn(b'reached capacity', full.data)
        self.assertEqual(
            self.client.post(
                f'/health-camp-registration/{registration_id}/cancel'
            ).status_code,
            404
        )

        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        cancelled = self.client.post(
            f'/health-camp-registration/{registration_id}/cancel',
            follow_redirects=True
        )
        self.assertIn(b'registration was cancelled', cancelled.data)
        conn = get_db()
        try:
            self.assertEqual(conn.execute(
                "SELECT registration_status FROM health_camp_registrations WHERE id = ?",
                (registration_id,)
            ).fetchone()[0], 'Cancelled')
        finally:
            conn.close()

    def test_officer_publishes_actual_camp_and_notifies_local_citizens(self):
        self.client.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        })
        response = self.client.post('/officer/health-camps', data={
            'camp_title': 'Recorded Community Health Camp',
            'camp_date': '2099-12-30',
            'start_time': '09:30 AM',
            'end_time': '12:30 PM',
            'venue': 'Adagal Primary Health Centre',
            'max_registrations': 25,
            'doctors_info': 'Dr. Recorded Medical Officer',
            'services_offered': 'Blood pressure and glucose screening'
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Health camp published', response.data)
        conn = get_db()
        try:
            camp = conn.execute(
                "SELECT id FROM health_camps WHERE camp_title = 'Recorded Community Health Camp'"
            ).fetchone()
            self.assertIsNotNone(camp)
            announcement = conn.execute("""
                SELECT id FROM notifications
                WHERE user_id = 4 AND title = 'Upcoming health camp: Recorded Community Health Camp'
            """).fetchone()
            self.assertIsNotNone(announcement)
            self.assertIsNone(conn.execute("""
                SELECT id FROM notifications
                WHERE user_id = 5 AND title = 'Upcoming health camp: Recorded Community Health Camp'
            """).fetchone())
        finally:
            conn.close()

    def test_complaint_image_is_private_and_owner_scoped(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        response = self.client.post('/citizen/submit-complaint', data={
            'category': 'Village Problems',
            'subcategory': 'Roads',
            'title': 'Broken road near the school',
            'description': 'The road surface is broken near the school and needs inspection.',
            'photo': (io.BytesIO(b'\x89PNG\r\n\x1a\n' + b'\x00' * 40), 'evidence.png', 'image/png')
        }, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 302)
        conn = get_db()
        try:
            complaint = conn.execute(
                "SELECT id, photo_url FROM complaints WHERE title = 'Broken road near the school'"
            ).fetchone()
            self.assertIsNotNone(complaint['photo_url'])
        finally:
            conn.close()
        image = self.client.get(
            f"/complaint/{complaint['id']}/media/photo"
        )
        try:
            self.assertEqual(image.status_code, 200)
            self.assertTrue(image.data.startswith(b'\x89PNG\r\n\x1a\n'))
        finally:
            image.close()
        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'citizen.two@example.test',
            'password': 'test-password'
        })
        self.assertEqual(
            self.client.get(f"/complaint/{complaint['id']}/media/photo").status_code,
            404
        )

    def test_officer_access_control(self):
        """Test Officer role isolation and grievance update"""
        # Login as officer assigned to Adagal
        self.client.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        }, follow_redirects=True)

        # Access officer dashboard
        dash_res = self.client.get('/officer/dashboard')
        self.assertEqual(dash_res.status_code, 200)
        self.assertIn(b"Adagal", dash_res.data)

        # Officer cannot access complaint from another Panchayat (Complaint 4 belongs to Alur-Sk GP 2)
        wrong_complaint_res = self.client.get('/officer/complaint/4', follow_redirects=True)
        self.assertIn(b"not in your jurisdiction", wrong_complaint_res.data)

        # Officer updates Adagal complaint 1
        update_res = self.client.post('/officer/complaint/1', data={
            'status': 'In Progress',
            'urgency': 'High',
            'priority_override_reason': 'Field inspection confirmed the obstruction.',
            'officer_action_notes': 'Contractor reached site with excavator',
            'citizen_response': 'Work has started; we will update you after the next inspection.',
            'resolution_notes': '',
            'request_additional_info': 'true'
        }, follow_redirects=True)
        self.assertEqual(update_res.status_code, 200)
        self.assertIn(b"updated successfully", update_res.data)
        conn = get_db()
        try:
            request_notification = conn.execute("""
                SELECT id FROM notifications
                WHERE user_id = 4
                  AND title LIKE 'Additional information requested:%'
            """).fetchone()
            self.assertIsNotNone(request_notification)
        finally:
            conn.close()

    def test_offline_bootstrap_authentication_and_assignment_scope(self):
        unauthorized = self.client.get('/api/offline/bootstrap')
        self.assertEqual(unauthorized.status_code, 401)
        self.assertIn('no-store', unauthorized.headers['Cache-Control'])

        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        citizen_bootstrap = self.client.get('/api/offline/bootstrap').get_json()
        self.assertEqual(citizen_bootstrap['identity']['role'], 'citizen')
        self.assertEqual(citizen_bootstrap['assigned_complaints'], [])

        officer_client = app.test_client()
        officer_client.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        })
        officer_bootstrap = officer_client.get('/api/offline/bootstrap').get_json()
        self.assertEqual(
            [complaint['id'] for complaint in officer_bootstrap['assigned_complaints']],
            [1]
        )
        self.assertEqual(len(officer_bootstrap['assigned_complaints'][0]['offline_version']), 64)
        self.assertNotIn('citizen_email', officer_bootstrap['assigned_complaints'][0])

    def test_offline_complaint_sync_is_idempotent_and_gp_scoped(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        payload = self.offline_complaint_payload('a4bf7500-12d4-43c0-98ba-217b63caa541')

        first = self.client.post('/api/offline/sync', json=payload)
        self.assertEqual(first.status_code, 201)
        first_result = first.get_json()
        self.assertTrue(first_result['tracking_id'].startswith('SG-'))

        duplicate = self.client.post('/api/offline/sync', json=payload)
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.get_json()['duplicate'])
        self.assertEqual(duplicate.get_json()['complaint_id'], first_result['complaint_id'])

        changed_payload = dict(payload, title='Changed after the first sync')
        conflict = self.client.post('/api/offline/sync', json=changed_payload)
        self.assertEqual(conflict.status_code, 409)

        conn = get_db()
        try:
            other_gp = conn.execute(
                "SELECT panchayat_id FROM users WHERE id = 5"
            ).fetchone()[0]
        finally:
            conn.close()
        wrong_scope = dict(
            self.offline_complaint_payload('32f0d7dc-d9a0-4b6c-9e7b-8a4c6875094d'),
            panchayat_id=other_gp
        )
        self.assertEqual(self.client.post('/api/offline/sync', json=wrong_scope).status_code, 403)

        spoofed_user = dict(
            self.offline_complaint_payload('97672eef-0d5f-4d7e-988b-443e70c2675f'),
            user_id=5
        )
        self.assertEqual(self.client.post('/api/offline/sync', json=spoofed_user).status_code, 403)

        conn = get_db()
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM complaints WHERE title = 'Offline road damage report'"
                ).fetchone()[0],
                1
            )
            sync_record = conn.execute(
                "SELECT user_id, panchayat_id, record_type FROM offline_sync_records WHERE client_uuid = ?",
                (payload['client_uuid'],)
            ).fetchone()
            self.assertEqual(tuple(sync_record), (4, payload['panchayat_id'], 'complaint'))
        finally:
            conn.close()

    def test_offline_sync_requires_csrf_token(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        app.config['WTF_CSRF_ENABLED'] = True
        try:
            bootstrap = self.client.get('/api/offline/bootstrap').get_json()
            payload = self.offline_complaint_payload('570b7bd0-2a6b-4db4-bfa3-d47492910d0b')
            missing_token = self.client.post('/api/offline/sync', json=payload)
            self.assertEqual(missing_token.status_code, 400)
            self.assertEqual(missing_token.get_json()['error'], 'CSRF token validation failed.')

            accepted = self.client.post(
                '/api/offline/sync',
                json=payload,
                headers={'X-CSRFToken': bootstrap['csrf_token']}
            )
            self.assertEqual(accepted.status_code, 201)
        finally:
            app.config['WTF_CSRF_ENABLED'] = False

    def test_offline_officer_actions_require_assignment_and_detect_conflicts(self):
        self.client.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        })
        bootstrap = self.client.get('/api/offline/bootstrap').get_json()
        complaint = bootstrap['assigned_complaints'][0]
        action = {
            'client_uuid': 'e201f7c4-99fb-4b60-ae2d-188017c7db1e',
            'user_id': 2,
            'panchayat_id': bootstrap['identity']['panchayat_id'],
            'record_type': 'action',
            'created_at': '2026-11-16T10:00:00.000Z',
            'server_record_id': complaint['id'],
            'base_version': complaint['offline_version'],
            'status': 'In Progress',
            'notes': 'Visited the road and recorded the damage.',
            'resolution_notes': ''
        }
        saved = self.client.post('/api/offline/sync-action', json=action)
        self.assertEqual(saved.status_code, 201)
        repeated = self.client.post('/api/offline/sync-action', json=action)
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.get_json()['duplicate'])

        refreshed = self.client.get('/api/offline/bootstrap').get_json()
        current_complaint = refreshed['assigned_complaints'][0]
        missing_resolution = dict(
            action,
            client_uuid='517d2918-a734-48a7-9995-d6c880a1c77f',
            base_version=current_complaint['offline_version'],
            status='Resolved',
            resolution_notes=''
        )
        self.assertEqual(
            self.client.post('/api/offline/sync-action', json=missing_resolution).status_code,
            400
        )
        resolution = dict(
            missing_resolution,
            client_uuid='694365fb-699a-46dc-b835-e5cc8465a106',
            resolution_notes='The damaged road section was repaired and inspected.'
        )
        self.assertEqual(self.client.post('/api/offline/sync-action', json=resolution).status_code, 201)

        conn = get_db()
        try:
            conn.execute("""
                INSERT INTO users (id, name, email, password_hash, role, panchayat_id)
                VALUES (6, 'Other GP 1 Officer', 'other.gp1@example.test', ?, 'officer', ?)
            """, (generate_password_hash('test-password'), bootstrap['identity']['panchayat_id']))
            conn.commit()
        finally:
            conn.close()
        other_officer = app.test_client()
        other_officer.post('/login', data={
            'email': 'other.gp1@example.test',
            'password': 'test-password'
        })
        self.assertEqual(
            other_officer.post('/api/offline/sync-action', json=dict(
                action,
                client_uuid='e2c28361-112f-4987-85e9-3cf39ad57f82',
                user_id=6,
                base_version='0' * 64
            )).status_code,
            404
        )

        stale = dict(
            action,
            client_uuid='3e356e07-4b05-4d79-a7b6-d50b87b6c22e',
            status='Rejected'
        )
        self.assertEqual(self.client.post('/api/offline/sync-action', json=stale).status_code, 409)

    def test_offline_photo_upload_is_scoped_and_idempotent(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        payload = self.offline_complaint_payload('9a97b33d-9e55-4c28-9ee6-3b6d02ae2689')
        complaint_response = self.client.post('/api/offline/sync', json=payload)
        complaint_id = complaint_response.get_json()['complaint_id']
        image_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
        form_data = {
            'client_uuid': '03a42f81-a183-4c66-8a38-824fe677eed9',
            'user_id': str(payload['user_id']),
            'panchayat_id': str(payload['panchayat_id']),
            'file': (io.BytesIO(image_bytes), 'evidence.png', 'image/png')
        }
        uploaded = self.client.post(
            f'/api/offline/complaint/{complaint_id}/attachments',
            data=form_data,
            content_type='multipart/form-data'
        )
        self.assertEqual(uploaded.status_code, 201)
        attachment = uploaded.get_json()

        repeated = self.client.post(
            f'/api/offline/complaint/{complaint_id}/attachments',
            data={
                'client_uuid': form_data['client_uuid'],
                'user_id': str(payload['user_id']),
                'panchayat_id': str(payload['panchayat_id']),
                'file': (io.BytesIO(image_bytes), 'evidence.png', 'image/png')
            },
            content_type='multipart/form-data'
        )
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.get_json()['duplicate'])

        invalid_mime = self.client.post(
            f'/api/offline/complaint/{complaint_id}/attachments',
            data={
                'client_uuid': 'c6957ff2-ea9e-4d7f-9f2b-99d61e846ddc',
                'user_id': str(payload['user_id']),
                'panchayat_id': str(payload['panchayat_id']),
                'file': (io.BytesIO(image_bytes), 'evidence.jpg', 'image/jpeg')
            },
            content_type='multipart/form-data'
        )
        self.assertEqual(invalid_mime.status_code, 415)

        photo = self.client.get(attachment['url'])
        try:
            self.assertEqual(photo.status_code, 200)
            self.assertEqual(photo.mimetype, 'image/png')
            self.assertIn('no-store', photo.headers['Cache-Control'])
        finally:
            photo.close()

        another_citizen = app.test_client()
        another_citizen.post('/login', data={
            'email': 'citizen.two@example.test',
            'password': 'test-password'
        })
        self.assertEqual(another_citizen.get(attachment['url']).status_code, 404)

    def test_admin_dashboard_and_export(self):
        """Test Admin oversight and CSV export"""
        # Login as Admin
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        }, follow_redirects=True)

        dash_res = self.client.get('/admin/dashboard')
        self.assertEqual(dash_res.status_code, 200)
        self.assertIn(b"District Administration & Oversight", dash_res.data)
        self.assertNotIn(b"4.2 Days Avg", dash_res.data)

        report_res = self.client.get('/admin/reports')
        self.assertEqual(report_res.status_code, 200)
        self.assertIn(b"complaintCategoryChart", report_res.data)
        self.assertIn(b"healthCampParticipationChart", report_res.data)
        self.assertNotIn(b"Gateway Active", report_res.data)
        district = next(
            row for row in self.client.get('/api/locations/districts').get_json()
            if row['name'] == 'Bagalkote'
        )
        taluk = next(
            row for row in self.client.get(
                '/api/locations/taluks',
                query_string={'district_id': district['id']}
            ).get_json() if row['name'] == 'Badami'
        )
        filtered_report = self.client.get(
            '/admin/reports',
            query_string={'district_id': district['id'], 'taluk_id': taluk['id']}
        )
        self.assertEqual(filtered_report.status_code, 200)
        self.assertIn(b'Bagalkote', filtered_report.data)
        self.assertIn(b'Badami', filtered_report.data)
        self.assertEqual(self.client.get('/admin/audit-logs').status_code, 200)

        # Export CSV
        csv_res = self.client.get('/admin/export/complaints')
        self.assertEqual(csv_res.status_code, 200)
        self.assertEqual(csv_res.content_type, 'text/csv; charset=utf-8')
        self.assertIn(b"Tracking ID", csv_res.data)

    def test_database_errors_show_error_state_instead_of_dashboard_values(self):
        conn = get_db()
        try:
            conn.execute("DROP TABLE complaints")
            conn.commit()
        finally:
            conn.close()

        response = self.client.get('/')
        self.assertEqual(response.status_code, 500)
        self.assertIn(b"Data temporarily unavailable", response.data)
        self.assertNotIn(b"0 complaints", response.data.lower())

    def test_dashboard_and_module_empty_states_use_no_fabricated_chart_data(self):
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        }, follow_redirects=True)
        conn = get_db()
        try:
            for table in (
                'complaints',
                'development_projects',
                'schools',
                'health_camps',
            ):
                conn.execute('DELETE FROM ' + table)
            conn.commit()
        finally:
            conn.close()

        report = self.client.get('/admin/reports')
        self.assertEqual(report.status_code, 200)
        self.assertIn(b'No complaint categories to chart.', report.data)
        self.assertIn(b'No development projects are recorded.', report.data)
        self.assertIn(b'No school records are available.', report.data)
        self.assertIn(b'No health camps are recorded.', report.data)

        budget = self.client.get('/budget')
        self.assertIn(b'No development project budget records are available.', budget.data)
        schools = self.client.get('/schools')
        self.assertIn(b'No school records are available for this location.', schools.data)
        camps = self.client.get('/health-camps')
        self.assertIn(b'No upcoming health camps have been scheduled.', camps.data)

    def test_health_camp_flow(self):
        """Test Health camp registration and attendance toggle"""
        # The test citizen registers for health camp 1
        self.client.post('/login', data={'email': 'citizen@example.test', 'password': 'test-password'})
        reg_res = self.client.post('/health-camp/1/register', data={
            'patient_name': 'Ramesh Sharma',
            'patient_age': 55,
            'patient_gender': 'Male',
            'contact_number': '9876543210',
            'medical_concerns': 'High BP and sugar check'
        }, follow_redirects=True)
        self.assertEqual(reg_res.status_code, 200)
        self.assertIn(b"Registration successful", reg_res.data)

        # Officer marks attended
        self.client.post('/logout')
        self.client.post('/login', data={'email': 'officer.one@example.test', 'password': 'test-password'})
        toggle_res = self.client.post('/officer/health-camp-reg/1/toggle-attended', follow_redirects=True)
        self.assertEqual(toggle_res.status_code, 200)
        conn = get_db()
        try:
            self.assertEqual(conn.execute(
                "SELECT attended FROM health_camp_registrations WHERE id = 1"
            ).fetchone()[0], 1)
        finally:
            conn.close()

    def test_school_and_meal_feedback(self):
        """Test school meal feedback and officer checklist update"""
        conn = get_db()
        try:
            conn.execute("""
                INSERT INTO midday_meal_logs (
                    id, school_id, date, menu_served, recorded_by_user_id
                ) VALUES (1, 1, '2026-12-01', 'Recorded test meal', 2)
            """)
            conn.commit()
        finally:
            conn.close()

        # Citizen provides meal feedback
        self.client.post('/login', data={'email': 'citizen@example.test', 'password': 'test-password'})
        fb_res = self.client.post('/school/1/meal-feedback', data={
            'meal_log_id': 1,
            'food_quality_rating': 5,
            'cleanliness_rating': 5,
            'remarks': 'Very fresh meal today'
        }, follow_redirects=True)
        self.assertEqual(fb_res.status_code, 200)
        self.assertIn(b"feedback about the recorded school meal has been saved", fb_res.data)
        self.client.post('/logout')
        self.client.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        })

    def test_officer_ai_suggestions_require_review_and_do_not_create_budgets(self):
        """Mocked recommendations are evidence-backed and reviewed, never budget-converted."""
        self.client.post('/login', data={'email': 'officer.one@example.test', 'password': 'test-password'})
        recommendation = {
            'title': 'Review recurring road reports',
            'problem': 'Road reports were recorded.',
            'suggested_action': 'Review the affected area in person.',
            'expected_public_benefit': 'Support evidence-based local planning.',
            'urgency': 'Medium',
            'confidence': 0.75,
            'evidence': [{
                'evidence_key': 'complaint-category-1',
                'category': 'Village Problems',
                'subcategory': 'Roads',
                'count': 1
            }],
            'limitations': 'A field inspection is required.',
            'resource_requirements': None
        }
        with patch('app.generate_development_recommendations', return_value={
            'status': 'complete', 'recommendations': [recommendation],
            'model': 'gemini-test', 'total_tokens': 30
        }):
            gen_res = self.client.post('/officer/ai-suggestions/generate', follow_redirects=True)
        self.assertEqual(gen_res.status_code, 200)
        self.assertIn(b"no budget estimate was generated", gen_res.data)
        self.assertIn(b"Not estimated", gen_res.data)
        conn = get_db()
        try:
            panchayat_id = conn.execute(
                "SELECT id FROM panchayats WHERE code = '215148'"
            ).fetchone()[0]
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM ai_recommendations WHERE panchayat_id = ?",
                (panchayat_id,)
            ).fetchone()[0], 1)
            project_count = conn.execute(
                "SELECT COUNT(*) FROM development_projects WHERE panchayat_id = ?",
                (panchayat_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        denied_conversion = self.client.post('/officer/ai-suggestions/1/convert')
        self.assertEqual(denied_conversion.status_code, 410)

        decision = self.client.post(
            '/officer/ai-recommendations/1/decision',
            data={'decision': 'Accepted', 'decision_note': 'Verified and accepted.'},
            follow_redirects=True
        )
        self.assertEqual(decision.status_code, 200)
        conn = get_db()
        try:
            self.assertEqual(conn.execute(
                'SELECT status FROM ai_recommendations WHERE id = 1'
            ).fetchone()[0], 'Accepted')
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM development_projects WHERE panchayat_id = ?",
                (panchayat_id,)
            ).fetchone()[0], project_count)
        finally:
            conn.close()

    def test_quality_inspection_submission(self):
        """Test recording a development work quality inspection"""
        self.client.post('/login', data={'email': 'officer.one@example.test', 'password': 'test-password'})
        insp_res = self.client.post('/officer/inspections', data={
            'project_id': 1,
            'stage': 'Finishing',
            'quality_score': 5,
            'remarks': 'Concrete cured for 14 days, surface smooth',
            'action_required': 'Road markings painting',
            'progress_percent': 85,
            'inspection_date': '2026-12-02'
        }, follow_redirects=True)
        self.assertEqual(insp_res.status_code, 200)
        self.assertIn(b"recorded successfully", insp_res.data)

    def test_geojson_endpoint(self):
        """Test /api/complaints/geojson"""
        self.client.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        res = self.client.get('/api/complaints/geojson?panchayat_id=1')
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data['type'], 'FeatureCollection')
        self.assertTrue(len(data['features']) > 0)

    def test_login_rejects_external_and_protocol_relative_redirects(self):
        malicious_targets = (
            '//evil.example/path',
            '///evil.example/path',
            '/%5c%5cevil.example/path',
            'https://evil.example/path'
        )
        for target in malicious_targets:
            with self.subTest(target=target):
                client = app.test_client()
                response = client.post(
                    '/login',
                    query_string={'next': target},
                    data={
                        'email': 'citizen@example.test',
                        'password': 'test-password'
                    }
                )
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.headers['Location'].startswith('/citizen'))
                self.assertNotIn('evil.example', response.headers['Location'])

        client = app.test_client()
        response = client.post(
            '/login',
            query_string={'next': '/budget'},
            data={
                'email': 'citizen@example.test',
                'password': 'test-password'
            }
        )
        self.assertEqual(response.headers['Location'], '/budget')

    def test_complaint_map_and_geojson_enforce_user_scope(self):
        unauthenticated = app.test_client()
        self.assertEqual(unauthenticated.get('/map').status_code, 302)
        self.assertEqual(
            unauthenticated.get('/api/complaints/geojson').status_code,
            302
        )

        conn = get_db()
        try:
            locations = {
                row['id']: row['panchayat_id']
                for row in conn.execute(
                    'SELECT id, panchayat_id FROM complaints WHERE id IN (1, 4)'
                )
            }
        finally:
            conn.close()

        citizen = app.test_client()
        citizen.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        citizen_features = citizen.get('/api/complaints/geojson').get_json()['features']
        self.assertEqual([feature['properties']['id'] for feature in citizen_features], [1])
        citizen_map = citizen.get('/map')
        self.assertIn(b'SG-2026-001', citizen_map.data)
        self.assertNotIn(b'SG-2026-004', citizen_map.data)

        officer = app.test_client()
        officer.post('/login', data={
            'email': 'officer.one@example.test',
            'password': 'test-password'
        })
        officer_features = officer.get('/api/complaints/geojson').get_json()['features']
        self.assertEqual([feature['properties']['id'] for feature in officer_features], [1])
        wrong_panchayat = officer.get(
            '/api/complaints/geojson',
            query_string={'panchayat_id': locations[4]}
        ).get_json()
        self.assertEqual(wrong_panchayat['features'], [])

        admin = app.test_client()
        admin.post('/login', data={
            'email': 'admin@example.test',
            'password': 'test-password'
        })
        admin_features = admin.get('/api/complaints/geojson').get_json()['features']
        self.assertEqual(
            {feature['properties']['id'] for feature in admin_features},
            {1, 4}
        )

    def test_security_headers_are_added_to_responses(self):
        response = self.client.get('/')
        self.assertIn("frame-ancestors 'none'", response.headers['Content-Security-Policy'])
        self.assertIn("object-src 'none'", response.headers['Content-Security-Policy'])
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(
            response.headers['Referrer-Policy'],
            'strict-origin-when-cross-origin'
        )
        self.assertIn('geolocation=(self)', response.headers['Permissions-Policy'])

    def test_csrf_protection_when_enabled(self):
        """Test that POST requests without valid CSRF token are blocked with 400 when enabled"""
        app.config['WTF_CSRF_ENABLED'] = True
        try:
            res = self.client.post('/login', data={'email': 'admin@example.test', 'password': 'test-password'})
            self.assertEqual(res.status_code, 400)
            self.assertIn(b"CSRF token validation failed", res.data)
        finally:
            app.config['WTF_CSRF_ENABLED'] = False

    def test_logout_is_post_only_and_csrf_protected(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        app.config['WTF_CSRF_ENABLED'] = True
        try:
            self.assertEqual(self.client.get('/logout').status_code, 405)
            self.assertEqual(self.client.post('/logout').status_code, 400)
            self.assertEqual(self.client.get('/citizen/dashboard').status_code, 200)
        finally:
            app.config['WTF_CSRF_ENABLED'] = False

    def test_logout_post_invalidates_the_server_session(self):
        self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        dashboard = self.client.get('/citizen/dashboard')
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'action="/logout"', dashboard.data)
        response = self.client.post('/logout')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get('/citizen/dashboard').status_code, 302)

    def test_authenticated_session_has_bounded_lifetime(self):
        response = self.client.post('/login', data={
            'email': 'citizen@example.test',
            'password': 'test-password'
        })
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session_data:
            self.assertTrue(session_data.permanent)
        self.assertEqual(app.permanent_session_lifetime.total_seconds(), 8 * 60 * 60)

    def test_officer_idor_prevention(self):
        """Test that Officer 2 cannot inspect or tamper with Officer 1's projects or health camps"""
        # Officer Two logs in (assigned to GP 2)
        self.client.post('/login', data={'email': 'officer.two@example.test', 'password': 'test-password'})
        
        # Project 1 belongs to GP 1 (Adagal). Officer Two attempts inspection on Project 1
        res = self.client.post('/officer/inspections', data={
            'project_id': 1,
            'stage': 'Excavation',
            'quality_score': 1,
            'remarks': 'Tamper attempt',
            'progress_percent': 10
        }, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"does not belong to your Gram Panchayat", res.data)

        # Health Camp 1 belongs to GP 1. Officer Two attempts toggling registration 1
        toggle_res = self.client.post('/officer/health-camp-reg/1/toggle-attended', follow_redirects=True)
        self.assertEqual(toggle_res.status_code, 200)
        self.assertIn(b"does not belong to your Gram Panchayat", toggle_res.data)

    def test_rating_range_validation(self):
        """Test rating range boundary enforcement (1 to 5)"""
        self.client.post('/login', data={'email': 'citizen@example.test', 'password': 'test-password'})
        
        # Submit invalid rating (-5) on complaint 1
        res = self.client.post('/complaint/1/rate', data={
            'rating': -5,
            'feedback': 'Invalid test'
        }, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"valid rating between 1 and 5", res.data)

        # Submit invalid rating (999) on project 1
        proj_res = self.client.post('/project/1/feedback', data={
            'rating': 999,
            'comment': 'Invalid test'
        }, follow_redirects=True)
        self.assertEqual(proj_res.status_code, 200)
        self.assertIn(b"valid rating between 1 and 5", proj_res.data)

    def test_household_and_family_member_flow(self):
        """Test citizen household registration and family member enrollment"""
        self.client.post('/login', data={'email': 'citizen@example.test', 'password': 'test-password'})
        
        # Register household
        hh_res = self.client.post('/citizen/household/register', data={
            'household_number': 'HH-BLR-01',
            'head_name': 'Test Citizen',
            'head_phone': '9988776655',
            'ward_number': 'Ward 4',
            'ration_card_number': 'RC-TEST-999',
            'address': 'Main Temple Road'
        }, follow_redirects=True)
        self.assertEqual(hh_res.status_code, 200)
        self.assertIn(b"registered successfully", hh_res.data)

        # Add family member
        fm_res = self.client.post('/citizen/household/add-member', data={
            'name': 'Sunita Citizen',
            'relationship': 'Spouse',
            'age': 28,
            'gender': 'Female',
            'masked_id': '4321'
        }, follow_redirects=True)
        self.assertEqual(fm_res.status_code, 200)
        self.assertIn(b"Sunita Citizen", fm_res.data)

    def test_poll_routes_and_tables_are_removed(self):
        for path in (
            '/voting',
            '/voting/1',
            '/voting/1/cast',
            '/voting/1/results',
            '/officer/voting',
            '/officer/voting/create',
            '/admin/voting',
            '/admin/voting/create'
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

        conn = get_db()
        try:
            poll_tables = conn.execute("""
                SELECT name FROM sqlite_master
                WHERE type = 'table'
                  AND name IN ('voting_events', 'voting_options',
                               'voter_participations', 'anonymous_ballots')
            """).fetchall()
            self.assertEqual(poll_tables, [])
        finally:
            conn.close()

    def test_admin_citizens_and_panchayats_management(self):
        """Test Admin Citizens registry and duplicate panchayat code handling"""
        self.client.post('/login', data={'email': 'admin@example.test', 'password': 'test-password'})
        
        # Access /admin/citizens
        cit_res = self.client.get('/admin/citizens')
        self.assertEqual(cit_res.status_code, 200)
        self.assertIn(b"Citizen Registry & Demographics", cit_res.data)

        # Search citizen by name
        search_res = self.client.get('/admin/citizens?q=Test+Citizen')
        self.assertEqual(search_res.status_code, 200)
        self.assertIn(b"Test Citizen", search_res.data)

        # Test duplicate panchayat code prevention (215148 already exists)
        dup_p_res = self.client.post('/admin/panchayats', data={
            'name': 'Duplicate Adagal',
            'code': '215148',
            'block': 'Badami',
            'district': 'Bagalkote'
        }, follow_redirects=True)
        self.assertEqual(dup_p_res.status_code, 200)
        self.assertIn(b"already exists", dup_p_res.data)

if __name__ == '__main__':
    unittest.main()
