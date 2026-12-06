# SmartDesk AT1 — Automated Tier-1 IT Help Desk

**Live Demo:** [https://smartdesk-at1.onrender.com](https://smartdesk-at1.onrender.com) *(Note: Hosted on Render's free tier—allow ~45 seconds for cold wake-up if inactive.)*

## Overview
SmartDesk AT1 is an automated Tier-1 IT support triage portal inspired by real-world help desk routines on the **GLPI** platform. Instead of technicians manually reading, categorizing, and logging repetitive employee complaints, SmartDesk classifies incoming issues, walks users through 3 targeted self-service troubleshooting steps, and formats unresolved cases into structured GLPI REST API ticket payloads.

## Core Capabilities
- **Automated Fault Triage:** Classifies incoming requests by fault type (`Logical/Software` vs. `Physical/Hardware`), category (`Network`, `Hardware`, `Software`, `Access`), urgency, and assigned support team.
- **Guided Self-Service Resolution:** Delivers step-by-step checks to resolve common Tier-1 issues before escalating to technical staff.
- **GLPI API Payload Generation:** Maps tickets directly to GLPI's `POST /apirest.php/Ticket` schema, including native status codes (`2` for Processing/Escalated, `6` for Closed), incident typing, priority levels, and ITIL category IDs.
- **IT Specialist Queue:** Dual-role interface allowing staff to inspect payloads, resolve escalations, and track resolution metrics in real time.

## Tech Stack
- **Backend:** Python, FastAPI, Uvicorn
- **Database:** SQLite (auto-initialized schema with seeded operational tickets)
- **Frontend:** Lightweight single-file HTML/CSS/JS

## Run Locally
1. Clone the repository and install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Add your API key to a `.env` file in the root directory:
```env
GROQ_API_KEY=your_api_key_here
```
3. Start the server:
```bash
uvicorn main:app --reload
```
