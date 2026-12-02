# SMARTGRAM - Village Development System
### Digital Governance Platform Connecting Citizens, Gram Panchayats & Administration

SmartGram is a digital governance platform designed to make local rural governance accessible, transparent, and responsive. It connects **Citizens**, **Gram Panchayat Officers**, and **District Administrators** to report civic issues, monitor public development budgets, inspect schools, and access welfare schemes and health camps.

The Panchayat directory is imported from `data/karnataka_gram_panchayats.csv` (5,949 LGD records across Karnataka's 31 districts). Startup imports are repeatable and add missing directory records without creating demo users or sample activity.

---

## 🌟 Key Highlights & Implementation Matrix

| # | Document Feature | Implementation Details |
|---|---|---|
| 1 | **Complaint Management** | Full multi-category grievance submission, unique tracking IDs (`SG-2026-xxxxx`), before/after photos, progress stepper, and citizen 5-star resolution rating. |
| 2 | **AI Complaint Classification** | Optional, consent-gated Gemini classification and priority advice. Responses are validated, stored as advisory history, and never replaced with a local or fabricated fallback when Gemini is unavailable. |
| 3 | **Village Problem Map** | Authenticated Leaflet.js & OpenStreetMap GIS interface scoped to the citizen's own complaints, the officer's assigned Panchayat, or admin access. Also includes GPS geolocation and map picker for complaint filing. |
| 4 | **Voice-Based Complaint Registration** | Integrated Web Speech API (`SpeechRecognition` / `webkitSpeechRecognition`) supporting English and Hindi (`en-IN` / `hi-IN`) with microphone pulse animation, live transcription, and editable text. |
| 5 | **Public Budget Transparency** | Real-time tracking of sanctioned funds vs expenditure, interactive Chart.js sector breakdown, contractor details, and live project completion bars (0% - 100%). |
| 6 | **AI-Based Development Suggestions** | Optional Gemini recommendations from Panchayat-scoped aggregate complaints, project, school, and health-camp data. Evidence is cited from the database, budgets are never guessed, and a human must accept, reject, or correct each recommendation. |
| 7 | **Govt Scheme Eligibility Checker** | Interactive non-sensitive wizard (Age, Gender, Occupation, Income, Land, Housing) evaluating against central & state schemes (PM-Kisan, PMAY-G, Jal Jeevan, Ayushman Bharat, MGNREGA, PM Ujjwala). |
| 8 | **Development Work Quality Inspection** | Quality audit module recording construction stage (Foundation, Masonry, Installation, Finishing), 1-5 star quality score, geo-tagged photos, corrective action notices, and public citizen feedback. |
| 9 | **School Development Module** | Directory of village schools, infrastructure checklist badges (Drinking water, separate girls/boys toilets, electricity, labs), and daily Midday Meal (MDM) logs with parent feedback. |
| 10 | **Health Camp Management** | Officers publish medical camps (doctors, specialty, services, slots); citizens register for free appointment slips with unique digital token IDs; officers toggle attendance. |
| 11 | **Notifications & Status Updates** | Real-time in-app notification center (unread badge counter) triggered on submission, status change, and camp announcements, with simulated SMS/Email transmission audit logs. |
| 12 | **Administration & Reports** | Management of Panchayats, officer account provisioning, system-wide analytics, resolution velocity, and 1-click export to CSV. |
| 13 | **Advanced Offline Mode** | Installable PWA shell, private IndexedDB work queue, offline citizen complaints/photos, assigned officer work, idempotent synchronization, and server-checked conflicts. |

---

## 👥 User Roles & Access Control

1. **Citizen:**
   - Sign up / log in with email or phone.
   - Choose relevant Gram Panchayat.
   - Report village, school, or health problems via text or voice.
   - Interactive map location picker with GPS geolocation.
   - Track grievance timeline and submit feedback/rating upon resolution.
   - Check welfare scheme eligibility and register for health camps.

2. **Village / Panchayat Officer (VDO / Gram Sevak):**
   - **Strict Access Control**: Officers strictly access records assigned to their Gram Panchayat.
   - Update complaint status (`Pending` &rarr; `Assigned` &rarr; `In Progress` &rarr; `Resolved` / `Rejected`).
   - Add field inspection notes, resolution reports, and proof photos.
   - View GIS field route map to plan on-site visits.
   - Run optional, rate-limited AI analysis using only aggregates for the assigned Panchayat.
   - Record construction quality inspections and update school infrastructure audits.
   - Publish health camps and track patient attendance.

3. **District Administration:**
   - Platform-wide oversight across all Gram Panchayats.
   - Manage Gram Panchayat records, census population, and budget allocations.
   - Provision and assign Officer accounts.
   - Sanction master development projects.
   - Audit simulated SMS/Email notification logs and export grievance reports to CSV.

---

## 🔑 Accounts

The application does not create default or demo accounts. Citizens can register from the sign-in page. Administrator and officer accounts must be provisioned by an authorized administrator.

---

## 🚀 Quickstart Guide

### 1. Requirements
- Python 3.10+ (Flask, Werkzeug, SQLite3 built-in)
- A modern browser with IndexedDB and Service Worker support.
- HTTPS for installation and offline use in production (localhost is treated as a secure context).

### 2. Run the Application
```bash
py run.py
```
On Windows, you can also double-click `start-smartgram.bat`.
Open **`http://127.0.0.1:5000`** in your web browser.
Sign in while online at least once on each device to initialize offline storage. In supported browsers, use the browser's install option to install SmartGram. The app shell is generic and public; authenticated pages and API responses are never service-worker cached.

### Advanced Offline Mode
- Open **Offline workspace** while online to cache the shell and assigned officer complaints. Citizens can register Village, School, and Health complaints and attach up to three JPEG, PNG, or WebP photos (5 MB each).
- Offline work is partitioned by the signed-in user and Gram Panchayat. Avoid shared devices; offline data expires after 24 hours without authenticated online activity. Signing out clears local work and is blocked if cleanup fails.
- Synchronization starts on app startup and connectivity restoration. Use **Sync now** or **Retry failed items** for manual control. A valid signed-in session is required; the server rechecks role, assignment, Gram Panchayat, and record versions.
- An officer action based on a stale complaint is retained as a conflict for review. The officer may rebase it against the current server version or discard it.
- `database.init_db()` applies `migrations/001_offline_sync.sql` idempotently; existing complaint records are not rewritten.
- Offline mode requires a previous online visit. It does not cache login/logout pages, private dashboards, API responses, or attachment URLs.

### Phase 8 security and operations reports
- [Audit summary](docs/PHASE_8_AUDIT_REPORT.md)
- [Security findings and residual risks](docs/PHASE_8_SECURITY_REPORT.md)
- [Test results](docs/PHASE_8_TEST_REPORT.md)
- [Performance review](docs/PHASE_8_PERFORMANCE_REPORT.md)
- [Database backup and restore procedure](docs/DATABASE_BACKUP_RESTORE.md)

### Production security configuration
Before deployment, set a long, randomly generated `SECRET_KEY` environment variable and run with `FLASK_ENV=production`. SmartGram intentionally refuses to start in production mode without this secret. Serve the application over HTTPS so secure session cookies and PWA installation work correctly.

### 3. Run Unit Tests
A test suite covering all services, authentication, access control, and API endpoints is provided:
```bash
python -m unittest test_app.py
```
The suite includes offline API authorization, CSRF, idempotency, attachment access, migration preservation, and conflict tests.

---

## 🏗️ Project Architecture

```
d:\anti\
├── app.py                     # Flask application routes, auth, views & APIs
├── config.py                  # Environment config & upload limits
├── database.py                # SQLite schema, connection lifecycle & public reference data
├── ai_service.py              # Validated, consent-gated Gemini advisory services
├── notification_service.py    # In-app notifications & simulated SMS/Email gateway
├── test_app.py                # Automated unit tests
├── migrations/
│   └── 001_offline_sync.sql   # Idempotency and secure attachment metadata
├── run.py                     # Application launcher
├── requirements.txt           # Python dependencies
├── data/
│   └── karnataka_gram_panchayats.csv # Karnataka LGD Gram Panchayat directory
├── static/
│   ├── css/
│   │   └── style.css          # Responsive design system & micro-interactions
│   ├── js/
│   │   ├── main.js            # General UI helpers, rating interactions
│   │   ├── offline-db.js      # IndexedDB transaction and store helpers
│   │   ├── offline-manager.js # Device identity, status, and logout cleanup
│   │   ├── sync-manager.js    # Retryable complaint/action/photo synchronization
│   │   ├── complaint-offline.js # Offline registration and officer actions
│   │   ├── voice.js           # Web Speech API speech-to-text integration
│   │   └── map.js             # Leaflet.js OpenStreetMap clustering & location picker
│   ├── manifest.json          # PWA install metadata
│   ├── service-worker.js      # Versioned public app-shell cache
│   └── icons/
│       ├── icon-192.png
│       └── icon-512.png
│   └── uploads/               # Grievance & inspection photo attachments
└── templates/
    ├── base.html              # Unified layout, navigation & notification bell
    ├── offline.html           # Generic offline workspace and fallback shell
    ├── index.html             # Public landing page with live KPIs & category portals
    ├── track_public.html      # Public grievance tracking by ID
    ├── map.html               # Role-scoped authenticated GIS map
    ├── budget.html            # Public budget transparency & Chart.js analytics
    ├── schemes.html           # Government scheme eligibility checker wizard
    ├── schools.html           # School infrastructure & midday meal feedback
    ├── health_camps.html      # Health camps directory & token booking
    ├── notifications.html     # User notification center
    ├── auth/
    │   ├── login.html         # Sign-in form
    │   └── register.html      # Citizen registration
    ├── citizen/
    │   ├── dashboard.html     # Citizen home, complaints list & token passes
    │   ├── submit_complaint.html # Multi-category form + voice + map picker + AI
    │   └── track_complaint.html  # Timeline audit trail, resolution proof & rating
    ├── officer/
    │   ├── dashboard.html     # Officer console scoped to assigned Panchayat
    │   ├── complaints.html    # Filterable complaints table
    │   ├── complaint_detail.html # Action notes, status update & photo proof
    │   ├── map.html           # GIS field visit route planning
    │   ├── ai_suggestions.html# Evidence-based recommendations and human review
    │   ├── inspections.html   # Civil work quality inspection module
    │   ├── schools.html       # School amenities updater & daily MDM log
    │   └── health_camps.html  # Publish camps & mark attendance
    └── admin/
        ├── dashboard.html     # District oversight & Panchayat scorecard
        ├── panchayats.html    # Panchayat registration & demographic management
        ├── officers.html      # Officer provisioning & assignment
        ├── projects.html      # Master project sanctions & fund allocations
        └── reports.html       # Analytics summaries, CSV export & notification logs
```
