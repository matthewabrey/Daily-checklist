from fastapi import FastAPI, HTTPException, File, UploadFile, Form, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, timezone, timedelta
import os
import io
import re
import csv
import secrets
from motor.motor_asyncio import AsyncIOMotorClient
import uuid
from bson import ObjectId
from pymongo import UpdateOne
from dotenv import load_dotenv
from sharepoint_integration import sharepoint_integration
from sharepoint_auto_sync import sharepoint_auto_sync
import telematics as tele
import go2clock as g2c
import payroll as pyr
import backup as bk
import birthdays as bd
import workshop as workshop_api
import procedures as procedures_api
import faults as faults_api
import stores as stores_api
import planner as planner_api
from cached_stats import get_cached_stats, invalidate_cache
from fieldplan_sync import download_fieldplan, FIELDPLAN_PATH, download_fieldmap, FIELDMAP_PATH
from servicing_export import build_servicing_workbook
from sync_utils import upsert_staff, upsert_assets, upsert_checklist_templates, upsert_service_check_templates, dedupe_collection
from asset_excel import parse_asset_workbook
import qrcode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import asyncio
import logging
import httpx

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()

app = FastAPI(title="Machine Checklist API")

# Scheduler for automatic SharePoint sync
scheduler = AsyncIOScheduler(timezone="Europe/London")

# CORS setup
CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---- Admin-only gate --------------------------------------------------------
#
# The API had no authentication of any kind: every one of its endpoints
# answered whoever typed the address, and the login screen only ever decided
# what the APP chose to show. That was survivable while it held checklists.
# It is not survivable now that it holds what each person is paid, so
# everything to do with wages, hours and costings sits behind this.
#
# The password travels in a header, never in the address, so it stays out of
# browser history, server logs and anything sitting in between.


# PAYROLL_PASSWORD, deliberately NOT anything beginning REACT_APP_.
#
# The app's existing admin password is REACT_APP_ADMIN_PASSWORD, which Create
# React App compiles INTO THE BROWSER BUNDLE — so it is served to everyone who
# loads the site and can be read out of the JavaScript in a few seconds. It
# also falls back to a value hardcoded in a public repo. It is a doorplate,
# not a lock, and reusing it here would have published the wages with it.
#
# This one is read only by the server and never reaches the frontend build.

def require_admin(x_admin_password: Optional[str] = Header(None)):
    expected = os.environ.get("PAYROLL_PASSWORD") or ""
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="PAYROLL_PASSWORD is not set on the server, so the wages and "
                   "costings pages are switched off. Set it in Railway — and do "
                   "not reuse REACT_APP_ADMIN_PASSWORD, which is public.")
    if not x_admin_password or not secrets.compare_digest(str(x_admin_password), expected):
        raise HTTPException(status_code=401, detail="That needs the admin password.")
    return True


# MongoDB setup with connection pooling and timeouts
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")

# Configure MongoDB client with performance settings
client = AsyncIOMotorClient(
    MONGO_URL,
    maxPoolSize=10,  # Connection pool size
    minPoolSize=1,
    maxIdleTimeMS=30000,  # Close idle connections after 30s
    serverSelectionTimeoutMS=5000,  # Fail fast if can't connect
    connectTimeoutMS=10000,  # Connection timeout
    socketTimeoutMS=30000,  # Socket timeout for queries
)
db = client[DB_NAME]

# Workshop: pre-service review -> job cards -> parts -> signed service sheets (v7.5)
workshop_api.init(db)
app.include_router(workshop_api.router)
procedures_api.init(db)
app.include_router(procedures_api.router)
# Faults (v7.9): urgency, workshop login banner, Seen + plan, off-road
faults_api.init(db, invalidate_cache)
app.include_router(faults_api.router)
# Stores + yearly planner (v8.2)
stores_api.init(db)
app.include_router(stores_api.router)
planner_api.init(db)
app.include_router(planner_api.router)

# Collections
# db.checklists - checklist records
# db.assets - machine/asset data
# db.staff - staff data
# db.repair_status - tracks acknowledged/completed status of repairs (NEW)
# db.sync_logs - SharePoint sync history

# Scheduled SharePoint sync function
async def scheduled_sharepoint_sync():
    """Scheduled task to sync staff list and assets from SharePoint at 9am daily"""
    logger.info("Starting scheduled SharePoint sync (staff + assets)...")
    try:
        result = await sharepoint_auto_sync.sync_all(db)
        await _save_job_lists()
        # Log the sync result
        await db.sync_logs.insert_one({
            'type': 'scheduled',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': result.get('success', False),
            'message': f"Staff: {result.get('staff', {}).get('message', 'N/A')}, Assets: {result.get('assets', {}).get('message', 'N/A')}",
            'staff_count': result.get('staff', {}).get('count', 0),
            'assets_count': result.get('assets', {}).get('assets_count', 0),
            'templates_count': result.get('assets', {}).get('templates_count', 0)
        })
        logger.info(f"Scheduled sync completed: Staff={result.get('staff', {}).get('success')}, Assets={result.get('assets', {}).get('success')}")
    except Exception as e:
        logger.error(f"Scheduled sync error: {str(e)}")
        await db.sync_logs.insert_one({
            'type': 'scheduled',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': False,
            'message': str(e),
            'staff_count': 0,
            'assets_count': 0
        })

# Scheduled FieldPlan (cropping map) download
async def scheduled_fieldplan_sync():
    """Scheduled task to re-download the external cropping FieldPlan daily"""
    try:
        size = await download_fieldplan()
        logger.info(f"Scheduled FieldPlan sync completed ({size} chars)")
    except Exception as e:
        logger.error(f"Scheduled FieldPlan sync error: {str(e)}")
    try:
        size = await download_fieldmap()
        logger.info(f"Scheduled FieldMap sync completed ({size} chars)")
    except Exception as e:
        logger.error(f"Scheduled FieldMap sync error: {str(e)}")

# Scheduled DailyWorkPlan pull
async def scheduled_workplan_sync():
    """Pull DailyWorkPlanApp.xlsx from SharePoint every hour and publish this
    week's plan. Failures are logged and nothing is overwritten — a missing
    file, an unreachable SharePoint or a workbook with no rows for this week
    all leave the live plan exactly as it was."""
    try:
        content = await asyncio.to_thread(_fetch_workplan_from_sharepoint)
    except Exception as e:
        logger.warning(f"Hourly workplan sync: couldn't fetch from SharePoint - {e}")
        await db.sync_logs.insert_one({
            'type': 'scheduled_workplan',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': False,
            'message': f"Couldn't fetch {WORKPLAN_XLSX_FILENAME} from SharePoint: {e}",
        })
        return
    try:
        result = await _import_workplan(content, f"SharePoint ({WORKPLAN_XLSX_FILENAME}), hourly")
        logger.info(f"Hourly workplan sync: {result['people']} people, week {result['week_start']}")
        await db.sync_logs.insert_one({
            'type': 'scheduled_workplan',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': True,
            'message': f"Workplan updated: {result['people']} people, week starting {result['week_start']}",
        })
    except ValueError as e:
        logger.warning(f"Hourly workplan sync skipped: {e}")
        await db.sync_logs.insert_one({
            'type': 'scheduled_workplan',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': False,
            'message': f"Left the current plan alone: {e}",
        })
    except Exception as e:
        logger.error(f"Hourly workplan sync error: {e}")

# Setup scheduler on startup
@app.on_event("startup")
async def startup_event():
    """Start the scheduler when the app starts"""
    # Name List + AssetList from SharePoint, every hour at :05
    scheduler.add_job(
        scheduled_sharepoint_sync,
        CronTrigger(minute=5, timezone="Europe/London"),
        id="daily_staff_sync",
        name="Hourly SharePoint Staff + Asset Sync",
        replace_existing=True
    )
    # Refresh the FieldPlan/FieldMap copies every hour at :15
    scheduler.add_job(
        scheduled_fieldplan_sync,
        CronTrigger(minute=15, timezone="Europe/London"),
        id="daily_fieldplan_sync",
        name="Hourly FieldPlan/FieldMap Download",
        replace_existing=True
    )
    # DailyWorkPlan from SharePoint, every hour at :35 — staggered so the
    # three downloads don't all land on the same minute
    scheduler.add_job(
        scheduled_workplan_sync,
        CronTrigger(minute=35, timezone="Europe/London"),
        id="hourly_workplan_sync",
        name="Hourly DailyWorkPlan Sync",
        replace_existing=True
    )
    # John Deere telematics inbox, every hour at :45
    scheduler.add_job(
        scheduled_telematics_ingest,
        CronTrigger(minute=45, timezone="Europe/London"),
        id="hourly_telematics_ingest",
        name="Hourly John Deere Telematics Ingest",
        replace_existing=True
    )
    # The emailed pay run and Go2Clock hours, every hour at :50
    scheduler.add_job(
        scheduled_payroll_inbox,
        CronTrigger(minute=50, timezone="Europe/London"),
        id="hourly_payroll_inbox",
        name="Hourly Payroll Inbox Read",
        replace_existing=True
    )
    # The job and crop lists are read on the way up, not only on the hour —
    # otherwise a deploy leaves them empty until five past
    try:
        out = await _save_job_lists()
        logger.info("Job lists at startup: %s", out)
    except Exception as e:
        logger.warning("Job lists not loaded at startup: %s", e)

    # Backup to SharePoint, once a night at 01:20 — after the day's data has
    # landed and well clear of the hourly syncs
    scheduler.add_job(
        scheduled_backup,
        CronTrigger(hour=1, minute=20, timezone="Europe/London"),
        id="nightly_backup",
        name="Nightly database backup to SharePoint",
        replace_existing=True
    )
    scheduler.start()
    logger.info("Scheduler started - staff/assets :05, maps :15, workplan :35, "
                "telematics :45, every hour (UK time); backup 01:20 nightly")
    # If a data copy was running when the server last stopped, it died with it —
    # say so plainly instead of leaving the panel stuck on "running".
    try:
        stuck = await db.pull_status.find_one({"key": "current"}, {"_id": 0})
        if stuck and stuck.get("state") == "running":
            await db.pull_status.update_one(
                {"key": "current"},
                {"$set": {
                    "state": "interrupted",
                    "message": "Stopped when the server restarted — press Start copy to carry on from where it got to.",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }},
            )
            logger.warning("Marked an interrupted data copy after restart")
    except Exception as e:
        logger.error(f"Could not check the data copy status: {e}")
    # Download the FieldPlan/FieldMap immediately if we don't have a copy yet
    if not os.path.exists(FIELDPLAN_PATH) or not os.path.exists(FIELDMAP_PATH):
        asyncio.create_task(scheduled_fieldplan_sync())

@app.on_event("shutdown")
async def shutdown_event():
    """Stop the scheduler when the app shuts down"""
    scheduler.shutdown()
    logger.info("Scheduler stopped")

@app.get("/api/fieldplan")
async def get_fieldplan():
    """Serve the self-hosted copy of the external cropping FieldPlan map"""
    if not os.path.exists(FIELDPLAN_PATH):
        try:
            await download_fieldplan()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Failed to fetch field plan: {str(e)}")
    return FileResponse(FIELDPLAN_PATH, media_type="text/html")

@app.get("/api/fieldmap")
async def get_fieldmap():
    """Serve the self-hosted copy of the external FieldMap (map with filters)"""
    if not os.path.exists(FIELDMAP_PATH):
        try:
            await download_fieldmap()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Failed to fetch field map: {str(e)}")
    return FileResponse(FIELDMAP_PATH, media_type="text/html")

@app.post("/api/fieldplan/refresh")
async def refresh_fieldplan():
    """Manually re-download the latest FieldPlan and FieldMap from the external site"""
    try:
        size = await download_fieldplan()
        map_size = await download_fieldmap()
        return {"success": True, "size": size, "map_size": map_size}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to refresh field plan: {str(e)}")

# Pydantic models
class Asset(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    check_type: str
    name: str  # Name of Implement
    make: str
    qr_printed: bool = False  # Whether QR code has been printed for this asset
    qr_printed_at: Optional[str] = None  # ISO timestamp when QR was printed
    
class Staff(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    employee_number: Optional[str] = None
    name: str
    active: bool = True
    workshop_control: Optional[str] = None  # "yes" or "no" from Workshop Control column
    admin_control: Optional[str] = None  # "yes" or "no" from Admin Control column
    manager_control: Optional[str] = None  # "yes" or "no" from Manager Control column
    
class ChecklistItem(BaseModel):
    item: str
    status: str = "unchecked"  # "unchecked", "satisfactory", "unsatisfactory", "n/a"
    notes: Optional[str] = None
    photos: Optional[List[dict]] = []
    compulsory: bool = False  # If True, item cannot be marked unsatisfactory when signing off
    sub_items: Optional[List[str]] = []  # Pre Service Sheet guidance bullets ("what to look at") for this section
    urgency: Optional[str] = None  # v7.9: "urgent" | "middle" | "low" when unsatisfactory
    off_road: Optional[bool] = None  # v7.9: reporter took the machine off the road
    
class ChecklistTemplateItem(BaseModel):
    item: str
    compulsory: bool = False

class ChecklistTemplate(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    check_type: str  # "daily_check", "grader_startup", "workshop_service"
    items: List[ChecklistTemplateItem]  # Now includes compulsory flag per item
    
class ServiceCheckTemplate(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    check_type: Optional[str] = None  # Asset check type this pre-service sheet applies to (e.g. "Irrigator")
    make: Optional[str] = None  # Legacy: make-specific sheet (pre-Excel seeding)
    name: str
    sections: List[str]
    section_details: List[dict] = []  # [{name, sub_items: [...]}] - sub-checks from the sheet's 3rd column
    sheet_name: Optional[str] = None
    updated_at: Optional[str] = None

class Checklist(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    employee_number: str
    staff_name: str
    machine_make: str
    machine_model: str
    check_type: str  # "daily_check", "grader_startup", "workshop_service", "fuel_mileage" or "pre_service_check"
    checklist_items: List[ChecklistItem] = []
    workshop_notes: Optional[str] = None
    workshop_photos: Optional[List[dict]] = []
    parts_required: Optional[List[str]] = []
    # Fuel and Mileage fields
    fuel_mileage: Optional[str] = None
    fuel_added: Optional[str] = None
    adblue_added: Optional[str] = None
    fuel_notes: Optional[str] = None
    completed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    status: str = "completed"
    
class ChecklistResponse(BaseModel):
    id: str
    employee_number: Optional[str] = None
    staff_name: str
    machine_make: str
    machine_model: str
    check_type: str
    checklist_items: List[ChecklistItem]
    workshop_notes: Optional[str] = None
    workshop_photos: Optional[List[dict]] = []
    parts_required: Optional[List[str]] = []
    # Fuel and Mileage fields
    fuel_mileage: Optional[str] = None
    fuel_added: Optional[str] = None
    adblue_added: Optional[str] = None
    fuel_notes: Optional[str] = None
    completed_at: datetime
    status: str

# Work Progress Tracking Models
class WorkEntry(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    job_id: str
    hectares_completed: float
    date_completed: str  # ISO date string
    entered_by: str  # Employee name
    entered_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

class Job(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str  # e.g., "Carrot Drilling"
    total_area: float  # Total hectares
    target_date: Optional[str] = None  # Target completion date (YYYY-MM-DD)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "active"  # "active" or "complete"

class JobCreate(BaseModel):
    name: str
    total_area: float
    target_date: Optional[str] = None  # Target completion date (YYYY-MM-DD)

class WorkEntryCreate(BaseModel):
    hectares_completed: float
    date_completed: Optional[str] = None  # If not provided, use today
    entered_by: str

# Near Miss and Suggestion Models
class NearMiss(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    description: str
    location: Optional[str] = None
    photos: List[str] = []  # Base64 encoded photos
    is_anonymous: bool = False
    submitted_by: Optional[str] = None  # Name if not anonymous
    employee_number: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    acknowledged: bool = False
    acknowledged_at: Optional[str] = None
    acknowledged_by: Optional[str] = None
    comments: List[dict] = []
    # Investigation fields
    severity: Optional[str] = None  # red, orange, green
    action_required: Optional[str] = None
    progress: Optional[str] = None  # not_started, in_progress, completed
    investigation_notes: Optional[str] = None
    no_swp_or_not_covered: bool = False  # No Safe Working Procedure or it doesn't cover this
    swp_training_not_received: bool = False  # Training on SWP not received by person
    trained_but_not_following: bool = False  # Trained but individual not following SWP
    investigated_by: Optional[str] = None
    investigated_at: Optional[str] = None

class NearMissCreate(BaseModel):
    description: str
    location: Optional[str] = None
    photos: List[str] = []
    is_anonymous: bool = False
    submitted_by: Optional[str] = None

class Suggestion(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str
    description: str
    category: Optional[str] = None  # Financial, Well Being, Health and Safety
    location: Optional[str] = None  # Farm, Field, Storage, Grading
    photos: List[str] = []  # Base64 encoded photos
    is_anonymous: bool = False
    submitted_by: Optional[str] = None
    employee_number: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "new"  # new, reviewed, implemented, declined
    reviewed_at: Optional[str] = None
    reviewed_by: Optional[str] = None
    review_notes: Optional[str] = None

class SuggestionCreate(BaseModel):
    title: str
    description: str
    category: Optional[str] = None
    location: Optional[str] = None
    photos: List[str] = []
    is_anonymous: bool = False
    submitted_by: Optional[str] = None

# Accident Models - Matching official accident record book
class Accident(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    report_number: Optional[str] = None
    
    # Section 1: About the person who had the accident
    injured_name: str
    injured_address: Optional[str] = None
    injured_postcode: Optional[str] = None
    injured_occupation: Optional[str] = None
    
    # Section 2: About you, the person filling in this record
    reporter_name: str
    reporter_address: Optional[str] = None
    reporter_postcode: Optional[str] = None
    reporter_occupation: Optional[str] = None
    
    # Section 3: About the accident
    accident_date: str  # Date of accident
    accident_time: str  # Time of accident
    accident_location: str  # Where it happened (room or place)
    accident_description: str  # How the accident happened / cause
    injury_details: Optional[str] = None  # What injury was suffered
    
    # Signature section
    signature_date: Optional[str] = None
    
    # Section 4: For the employee only - consent
    employee_consent: bool = False
    employee_signature_date: Optional[str] = None
    
    # Section 5: For the employer only - RIDDOR
    riddor_reportable: bool = False
    riddor_how_reported: Optional[str] = None
    riddor_date_reported: Optional[str] = None
    employer_signature: Optional[str] = None
    
    # Additional fields
    photos: List[str] = []
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "new"  # new, investigating, closed
    comments: List[dict] = []
    investigation_notes: Optional[str] = None
    investigated_by: Optional[str] = None
    investigated_at: Optional[str] = None

class AccidentCreate(BaseModel):
    # Section 1
    injured_name: str
    injured_address: Optional[str] = None
    injured_postcode: Optional[str] = None
    injured_occupation: Optional[str] = None
    
    # Section 2
    reporter_name: str
    reporter_address: Optional[str] = None
    reporter_postcode: Optional[str] = None
    reporter_occupation: Optional[str] = None
    
    # Section 3
    accident_date: str
    accident_time: str
    accident_location: str
    accident_description: str
    injury_details: Optional[str] = None
    
    # Section 4
    employee_consent: bool = False
    
    # Photos
    photos: List[str] = []

# Whistleblowing Models
class Whistleblow(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str
    description: str
    category: Optional[str] = None  # Financial, Health and Safety, Misconduct, Other
    location: Optional[str] = None
    is_anonymous: bool = True  # Default anonymous for whistleblowing
    submitted_by: Optional[str] = None
    employee_number: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "new"  # new, investigating, resolved, dismissed
    investigated_at: Optional[str] = None
    investigated_by: Optional[str] = None
    investigation_notes: Optional[str] = None
    comments: List[dict] = []

class WhistleblowCreate(BaseModel):
    title: str
    description: str
    category: Optional[str] = None
    location: Optional[str] = None
    is_anonymous: bool = True
    submitted_by: Optional[str] = None

# Training Record Models
class TraineeSignature(BaseModel):
    employee_id: Optional[str] = None
    employee_name: str
    is_agency: bool = False
    signed: bool = False
    signed_at: Optional[str] = None
    signature_data: Optional[str] = None  # Base64 signature image

class TrainingRecord(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    swp_number: str  # Safe Working Practice number
    swp_version: str
    department: str
    training_date: str
    notes: Optional[str] = None
    trainer_name: str
    trainer_employee_number: Optional[str] = None
    trainees: List[TraineeSignature] = []
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "pending_signatures"  # pending_signatures, completed
    added_to_sage_hr: bool = False
    added_to_sage_hr_at: Optional[str] = None
    added_to_sage_hr_by: Optional[str] = None

class TrainingRecordCreate(BaseModel):
    swp_number: str
    swp_version: str
    department: str
    training_date: str
    notes: Optional[str] = None
    trainer_name: str
    trainer_employee_number: Optional[str] = None
    trainees: List[dict] = []  # List of {employee_id, employee_name, is_agency}

# Initialize data
async def initialize_data():
    # Check if data already exists
    asset_count = await db.assets.count_documents({})
    staff_count = await db.staff.count_documents({})
    
    # Skip asset initialization - assets should be uploaded via Admin Panel
    # using AssetList.xlsx with proper format (Check Type | Name | Make)
    if asset_count == 0:
        print("No assets found. Please upload AssetList.xlsx via Admin Panel.")
    
    if staff_count == 0:
        # Staff data from Excel
        staff_names = [
            "Abbie Nixon", "Adrian-Stefan Iovu", "Alan Day", "Andrew Rose", "Andy Browning",
            "Angele Ganitauskiene", "Angele Samuliene", "Armen Saakov", "Audrius Ambramavicius",
            "Biser Aleksiev", "Biser Borisov", "Bonnie Oakley", "Caitlin Barnes",
            "Christopher Marsh", "Clive Bowman", "Cristinel Susma", "Dimitar Boev",
            "Dumitru Verdes", "Edis Daud", "Florin Iovu", "Gary Harrowing",
            "Gheorghe Caraman", "Gina Caraman", "Ginka Koleva", "Hayden Bennett",
            "Hazel Cassinelli", "Hristo Samardzhiev", "Ion Dascal", "Iurii Cujba",
            "Jake Murfitt", "James Butler", "James Rogerson", "Jerry Langridge",
            "Jon Pearson", "Julian Ingleson", "Kasim Yusein", "Kieran Button",
            "Kieran Rushbrook", "Kostadin Stoyanov", "Lilyana Babakova", "Lina Barkauskyte",
            "Maclafan Mugova", "Marcus Patience", "Mark Belton", "Mike Cameron",
            "Milka Nankova", "Nilyay Yovu-Saami", "Nurten Yusein", "Paul Churchyard",
            "Paul Dye", "Rafal Trela", "Razvan Laszlo", "Rhys Le-Gallez",
            "Richard Stennett", "Robert Northwood", "Samuel Watkins", "Shevked Halibryam",
            "Simon Denton", "Stephen Tortice", "Stoyan Stoyanov", "Stuart Hatch",
            "Tamas Kishajdu", "Tanta Laszlo", "Terry Davidson", "Tomas Urbutis",
            "Tommy Kefford", "Victoria Dascal", "Violeta Stoyanova", "Zander Britton"
        ]
        
        for staff_name in staff_names:
            staff = Staff(name=staff_name)
            staff_dict = staff.dict()
            await db.staff.insert_one(staff_dict)
            
        # Add admin employee 
        admin_staff = Staff(employee_number="4444", name="Admin User", admin_control="yes", manager_control="yes")
        admin_dict = admin_staff.dict()
        await db.staff.insert_one(admin_dict)

async def initialize_workplan_data():
    """Seed default jobs and colour categories for the Daily Workplan feature."""
    if await db.workplan_jobs.count_documents({}) == 0:
        default_jobs = [
            "AD", "Accommodation", "Band Spraying", "Bed Tilling", "Bed Cracker",
            "Bed Mixing", "Bed Chopping", "Box Sorting", "Due Back IN", "Bowser",
            "Carting Crop", "Carting Manure", "Chitting Seed", "Chickens", "Course",
            "Dam Diking", "De Bagging", "Deep Cultivation", "Destoning", "Digging",
            "Drain Jetting", "Drilling", "Estate Work", "Flailing", "Fencing", "360 Work",
            "Fertiliser Spreading", "Night Destoning", "Fleecing", "Forklift", "Finished",
            "Grading", "Harvest", "Hedge Cutting", "Headland Cultivation", "Hoeing",
            "Holiday", "MOTHERS DAY", "Irrigation Moving", "Irrigation Overground",
            "Irrigation Service", "Irrigation Underground", "Loadall", "Keeble",
            "Loading - JCB", "Off", "Muck Spreading", "Office Work", "Rolling", "PARTY",
            "Planting", "Ploughing", "Poly Laying", "Poly Lifting", "Packing", "On Call",
            "re-ridging", "Rotavating", "Ridging", "Sample Digging", "Seed",
            "Service Cultivation", "Service Harvest", "Service Other",
            "Service Planting/Drill", "Shallow Cultivation", "Shooting", "Sickness",
            "Spraying", "Storage", "Stone Burying", "Tractor Shed", "Tractor Only Broken",
            "Training", "TWB", "Wind rowing", "Wheel Change", "Weeding", "Topping",
            "Tractor Only Spare", "Fert bowser", "QC", "Irrigation",
            "Wet Day Jobs", "Webb Repair", "Shelfs To Sort In Workshop",
            "Clean Work Vans", "Paint Rest Room / Toitlets", "Sort Camp Pad Out",
            "Thorpe Farm Tidy", "Poly / Fleece Sort out", "Trees over larkshall fence"
        ]
        for i, name in enumerate(default_jobs):
            await db.workplan_jobs.insert_one({"id": str(uuid.uuid4()), "name": name, "order": i})

    if await db.workplan_colors.count_documents({}) == 0:
        default_colors = [
            ("Onions", "#16a34a"),
            ("Carrots", "#f97316"),
            ("Potatoes", "#a16207"),
            ("Larkshall", "#0ea5e9"),
            ("Snetterton", "#a855f7"),
            ("Off / Holiday", "#ef4444"),
            ("Servicing", "#eab308"),
        ]
        for i, (name, color) in enumerate(default_colors):
            await db.workplan_colors.insert_one({"id": str(uuid.uuid4()), "name": name, "color": color, "order": i})

@app.on_event("startup")
async def startup_data_init():
    await initialize_data()
    await initialize_workplan_data()
    await migrate_existing_checklists()
    await ensure_indexes()

async def ensure_indexes():
    """Ensure all required indexes exist for performance"""
    try:
        print("Ensuring database indexes...")
        
        # Checklists indexes - optimized for common queries
        await db.checklists.create_index([("completed_at", -1)])
        await db.checklists.create_index([("check_type", 1)])
        await db.checklists.create_index([("check_type", 1), ("completed_at", -1)])
        await db.checklists.create_index([("machine_make", 1)])
        await db.checklists.create_index([("machine_make", 1), ("completed_at", -1)])  # For by-machine queries
        await db.checklists.create_index([("machine_make", 1), ("machine_model", 1), ("completed_at", -1)])  # Compound index
        await db.checklists.create_index([("employee_number", 1)])
        await db.checklists.create_index([("id", 1)])
        await db.checklists.create_index([("checklist_items.status", 1)])
        
        # Assets indexes
        await db.assets.create_index([("make", 1)])
        await db.assets.create_index([("make", 1), ("name", 1)])
        
        # Staff indexes
        await db.staff.create_index([("employee_number", 1)])
        await db.staff.create_index([("active", 1)])
        await db.staff.create_index([("birthday", 1)])
        await db.payroll_files.create_index([("name", 1)], unique=True)
        await db.birthday_seen.create_index(
            [("employee_number", 1), ("year", 1)], unique=True)
        
        # Repair status indexes
        await db.repair_status.create_index([("repair_id", 1)])
        await db.repair_status.create_index([("acknowledged", 1)])
        await db.repair_status.create_index([("completed", 1)])

        # Payroll hours from Go2Clock
        await db.timesheet_days.create_index([("key", 1), ("date", 1)], unique=True)
        await db.timesheet_days.create_index([("employee_number", 1), ("date", -1)])
        await db.timesheet_days.create_index([("week_start", 1)])
        await db.timesheet_weeks.create_index([("key", 1), ("week_start", 1)], unique=True)
        await db.timesheet_weeks.create_index([("week_start", -1)])
        await db.timesheet_links.create_index([("key", 1)], unique=True)

        # Payroll cost
        await db.payroll_people.create_index(
            [("period_start", 1), ("payroll_id", 1)], unique=True)
        await db.payroll_people.create_index([("employee_number", 1)])
        await db.payroll_periods.create_index([("period_start", -1)], unique=True)

        print("Database indexes ensured successfully")
    except Exception as e:
        print(f"Warning: Could not create some indexes: {e}")

async def migrate_existing_checklists():
    """Add check_type field to existing checklists that don't have it"""
    try:
        # Find checklists without check_type field
        checklists_to_update = await db.checklists.find({"check_type": {"$exists": False}}).to_list(length=5000)
        
        if checklists_to_update:
            print(f"Migrating {len(checklists_to_update)} existing checklists...")
            
            # Update each checklist to add check_type as "daily_check" (assuming old records were daily checks)
            for checklist in checklists_to_update:
                # Convert old "checked" boolean to new "status" format
                if checklist.get('checklist_items'):
                    for item in checklist['checklist_items']:
                        if 'checked' in item and 'status' not in item:
                            item['status'] = 'satisfactory' if item['checked'] else 'unchecked'
                            item.pop('checked', None)  # Remove old field
                
                await db.checklists.update_one(
                    {"_id": checklist["_id"]}, 
                    {"$set": {
                        "check_type": "daily_check",
                        "workshop_notes": None,
                        "checklist_items": checklist.get('checklist_items', [])
                    }}
                )
            print(f"Successfully migrated {len(checklists_to_update)} checklists")
    except Exception as e:
        print(f"Migration error: {e}")

# API Routes
@app.get("/api/health")
async def health_check():
    """Health check with database connectivity test"""
    try:
        # Quick database ping
        await db.command("ping")
        return {
            "status": "healthy",
            "database": "connected",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        return {
            "status": "unhealthy",
            "database": "disconnected",
            "error": str(e),
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

class EmployeeLoginRequest(BaseModel):
    employee_number: str

@app.post("/api/auth/employee-login")
async def employee_login(request: EmployeeLoginRequest):
    """Authenticate employee by number"""
    try:
        # Find employee by number
        employee = await db.staff.find_one({
            "employee_number": request.employee_number,
            "active": True
        }, {"_id": 0})
        
        print(f"[DEBUG] employee_login: Looking up {request.employee_number}")
        print(f"[DEBUG] employee_login: Found employee: {employee}")
        
        if employee:
            result = {
                "success": True,
                "employee": {
                    "employee_number": employee["employee_number"],
                    "name": employee["name"],
                    "workshop_control": employee.get("workshop_control", None),
                    "admin_control": employee.get("admin_control", None),
                    "manager_control": employee.get("manager_control", None)
                }
            }
            print(f"[DEBUG] employee_login: Returning: {result}")
            return result
        else:
            raise HTTPException(status_code=401, detail="Invalid employee number or account inactive")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Login failed: {str(e)}")

@app.get("/api/auth/validate/{employee_number}")
async def validate_employee(employee_number: str):
    """Validate if employee number is active"""
    try:
        employee = await db.staff.find_one({
            "employee_number": employee_number,
            "active": True
        }, {"_id": 0})
        
        if employee:
            return {
                "valid": True, 
                "name": employee["name"],
                "workshop_control": employee.get("workshop_control", None),
                "admin_control": employee.get("admin_control", None),
                "manager_control": employee.get("manager_control", None)
            }
        else:
            return {"valid": False}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Validation failed: {str(e)}")

@app.get("/api/debug/check-admin")
async def debug_check_admin():
    """Debug endpoint to check admin account workshop_control - REMOVE IN PRODUCTION"""
    try:
        admin = await db.staff.find_one({"employee_number": "4444"}, {"_id": 0})
        db_name = os.environ.get("DB_NAME", "not_set")
        return {
            "db_name": db_name,
            "admin_found": admin is not None,
            "admin_data": admin if admin else None,
            "code_version": "2024-11-11-v3-navigation-buttons"
        }
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/admin/deactivate-employee/{employee_number}")
async def deactivate_employee(employee_number: str):
    """Deactivate employee (block access)"""
    try:
        result = await db.staff.update_one(
            {"employee_number": employee_number},
            {"$set": {"active": False}}
        )
        
        if result.modified_count > 0:
            return {"message": f"Employee {employee_number} deactivated successfully"}
        else:
            raise HTTPException(status_code=404, detail="Employee not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to deactivate employee: {str(e)}")

@app.post("/api/admin/activate-employee/{employee_number}")
async def activate_employee(employee_number: str):
    """Reactivate employee"""
    try:
        result = await db.staff.update_one(
            {"employee_number": employee_number},
            {"$set": {"active": True}}
        )
        
        if result.modified_count > 0:
            return {"message": f"Employee {employee_number} activated successfully"}
        else:
            raise HTTPException(status_code=404, detail="Employee not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to activate employee: {str(e)}")

@app.post("/api/admin/grant-admin/{employee_number}")
async def grant_admin_access(employee_number: str):
    """Grant admin and workshop control to an employee"""
    try:
        # Update ALL documents with this employee number
        result = await db.staff.update_many(
            {"employee_number": employee_number},
            {"$set": {"admin_control": "yes", "workshop_control": "yes", "manager_control": "yes"}}
        )
        
        if result.modified_count > 0:
            return {"message": f"Admin access granted to {employee_number}", "modified": result.modified_count}
        else:
            raise HTTPException(status_code=404, detail="Employee not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to grant admin access: {str(e)}")

@app.get("/api/admin/employee-activity")
async def get_employee_activity():
    """Get employee usage statistics"""
    try:
        # Get recent checklists with employee info (last 90 days for performance)
        ninety_days_ago = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        checklists = await db.checklists.find(
            {"completed_at": {"$gte": ninety_days_ago}}, 
            {"_id": 0, "employee_number": 1, "staff_name": 1, "completed_at": 1}
        ).to_list(length=10000)
        
        # Count activity by employee
        activity = {}
        for checklist in checklists:
            emp_num = checklist.get('employee_number', 'Unknown')
            if emp_num not in activity:
                activity[emp_num] = {
                    "employee_number": emp_num,
                    "staff_name": checklist.get('staff_name', 'Unknown'),
                    "total_checks": 0,
                    "last_activity": None
                }
            
            activity[emp_num]["total_checks"] += 1
            
            # Update last activity
            completed_at = checklist.get('completed_at')
            if completed_at and (not activity[emp_num]["last_activity"] or completed_at > activity[emp_num]["last_activity"]):
                activity[emp_num]["last_activity"] = completed_at
        
        return list(activity.values())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get employee activity: {str(e)}")

ACTIVE_ASSETS = {"retired": {"$ne": True}}

@app.get("/api/staff", response_model=List[Staff])
async def get_staff(include_inactive: bool = False):
    query = {} if include_inactive else {"active": {"$ne": False}}
    staff_list = await db.staff.find(query, {"_id": 0}).to_list(length=1000)  # Max 1000 staff
    return staff_list

@app.get("/api/assets/makes", response_model=List[str])
async def get_makes():
    makes = await db.assets.distinct("make", ACTIVE_ASSETS)
    return sorted(makes)

@app.get("/api/assets/names/{make}", response_model=List[str])
async def get_names_by_make(make: str):
    names = await db.assets.distinct("name", {"make": make, **ACTIVE_ASSETS})
    return sorted(names)

@app.get("/api/assets/checktype/{make}/{name:path}")
async def get_checktype_by_make_and_name(make: str, name: str):
    asset = await db.assets.find_one({"make": make, "name": name}, {"_id": 0})
    if asset:
        check_type = asset["check_type"]
        # Handle nested check_type objects (from old data format)
        if isinstance(check_type, dict) and "check_type" in check_type:
            check_type = check_type["check_type"]
        return {"check_type": check_type}
    else:
        raise HTTPException(status_code=404, detail="Asset not found")

@app.get("/api/service-check-templates", response_model=List[ServiceCheckTemplate])
async def get_service_check_templates():
    return await db.service_check_templates.find({}, {"_id": 0}).to_list(length=100)

def _exact_ci(value: str) -> dict:
    return {"$regex": f"^{re.escape(value.strip())}$", "$options": "i"}

@app.get("/api/service-check-templates/for-asset", response_model=ServiceCheckTemplate)
async def get_service_check_template_for_asset(check_type: str = "", make: str = ""):
    """Pre Service Sheet for a machine: matched on its check type (from AssetList tabs), legacy make sheets as fallback"""
    template = None
    if check_type.strip():
        template = await db.service_check_templates.find_one({"check_type": _exact_ci(check_type)}, {"_id": 0})
    if not template and make.strip():
        template = await db.service_check_templates.find_one(
            {"check_type": {"$in": [None, ""]}, "make": _exact_ci(make)}, {"_id": 0}
        )
    if not template:
        raise HTTPException(status_code=404, detail="No pre-service check template for this machine")
    return template

@app.get("/api/assets", response_model=List[Asset])
async def get_all_assets():
    assets = await db.assets.find(ACTIVE_ASSETS, {"_id": 0}).to_list(length=1000)  # Max 1000 assets
    return assets

@app.get("/api/assets/qr-labels")
async def get_all_qr_labels():
    """Get list of all assets with QR code URLs and print status for printing page"""
    assets = await db.assets.find(ACTIVE_ASSETS, {"_id": 0}).to_list(length=10000)
    
    # Add QR code URL to each asset and ensure qr_printed field exists
    from urllib.parse import quote
    for asset in assets:
        # v8.2: encoded query form, so names with / # ? & still make a working image
        asset["qr_url"] = f"/api/assets/qr-image?make={quote(asset.get('make', ''), safe='')}&name={quote(asset.get('name', ''), safe='')}"
        # Ensure qr_printed field exists (for backward compatibility)
        if 'qr_printed' not in asset:
            asset['qr_printed'] = False
        if 'qr_printed_at' not in asset:
            asset['qr_printed_at'] = None
    
    return assets

def qr_png(qr_data: str):
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    qr.add_data(qr_data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    img_bytes = io.BytesIO()
    img.save(img_bytes, format='PNG')
    img_bytes.seek(0)
    return StreamingResponse(img_bytes, media_type="image/png")


@app.get("/api/assets/qr-image")
async def get_asset_qr_image(make: str, name: str):
    """QR code for a machine (v8.2: query form, safe for any name)"""
    return qr_png(f"MACHINE:{make}:{name}")


@app.get("/api/assets/resolve-qr")
async def resolve_qr(code: str):
    """v8.2: one place that reads a scanned code. MACHINE:<make>:<name> (name may contain ':'),
    an old ?make=&name= URL, or an asset id. Says when the label is for a retired (renamed or
    removed) machine, so the check isn't filed under a name that no longer exists."""
    from urllib.parse import urlparse, parse_qs
    code = (code or "").strip()
    if code.startswith("PART:"):
        return {"kind": "part", "part_id": code[5:]}
    make = name = None
    asset = None
    m = re.match(r"^MACHINE:([^:]*):(.*)$", code)
    if m:
        make, name = m.group(1), m.group(2)
    elif code.lower().startswith("http"):
        q = parse_qs(urlparse(code).query)
        make, name = (q.get("make") or [None])[0], (q.get("name") or [None])[0]
    else:
        asset = await db.assets.find_one({"id": code}, {"_id": 0})
    if asset is None and make is not None and name is not None:
        asset = await db.assets.find_one({"make": make, "name": name, "retired": {"$ne": True}}, {"_id": 0}) \
            or await db.assets.find_one({"make": make, "name": name}, {"_id": 0})
    if not asset:
        raise HTTPException(status_code=404, detail="That QR code doesn't match any machine")
    return {"kind": "machine", "id": asset.get("id"), "make": asset.get("make"), "name": asset.get("name"),
            "check_type": asset.get("check_type"), "retired": bool(asset.get("retired"))}


@app.get("/api/assets/qr/{make}/{name}")
async def get_asset_qr_code(make: str, name: str):
    """Generate QR code for a machine (old path form; kept for labels already printed from it)"""
    # Create QR code data
    qr_data = f"MACHINE:{make}:{name}"
    
    # Generate QR code
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(qr_data)
    qr.make(fit=True)
    
    # Create image
    img = qr.make_image(fill_color="black", back_color="white")
    
    # Save to bytes
    img_bytes = io.BytesIO()
    img.save(img_bytes, format='PNG')
    img_bytes.seek(0)
    
    return StreamingResponse(img_bytes, media_type="image/png")

@app.get("/api/assets/{asset_id}")
async def get_asset_by_id(asset_id: str):
    """Get a single asset by ID"""
    asset = await db.assets.find_one({"id": asset_id}, {"_id": 0})
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    return asset

@app.post("/api/assets/mark-qr-printed")
async def mark_assets_qr_printed(asset_ids: List[str]):
    """Mark multiple assets as having their QR codes printed"""
    timestamp = datetime.now(timezone.utc).isoformat()
    
    result = await db.assets.update_many(
        {"id": {"$in": asset_ids}},
        {"$set": {"qr_printed": True, "qr_printed_at": timestamp}}
    )
    
    return {
        "success": True,
        "modified_count": result.modified_count,
        "timestamp": timestamp
    }

@app.post("/api/assets/reset-qr-status")
async def reset_asset_qr_status(asset_ids: List[str]):
    """Reset QR printed status for specified assets (useful if labels need reprinting)"""
    result = await db.assets.update_many(
        {"id": {"$in": asset_ids}},
        {"$set": {"qr_printed": False, "qr_printed_at": None}}
    )
    
    return {
        "success": True,
        "modified_count": result.modified_count
    }

@app.post("/api/checklists", response_model=ChecklistResponse)
async def create_checklist(checklist: Checklist):
    # Validate compulsory items - if any compulsory item is marked unsatisfactory, reject the checklist
    if checklist.checklist_items:
        failed_compulsory_items = []
        for item in checklist.checklist_items:
            if item.compulsory and item.status == 'unsatisfactory':
                failed_compulsory_items.append(item.item)
        
        if failed_compulsory_items:
            item_list = ", ".join(failed_compulsory_items[:3])  # Show first 3 items
            if len(failed_compulsory_items) > 3:
                item_list += f" and {len(failed_compulsory_items) - 3} more"
            raise HTTPException(
                status_code=400, 
                detail=f"Cannot sign off: Compulsory check(s) failed: {item_list}. Please resolve these issues before completing the checklist."
            )
    
    checklist_dict = checklist.dict()
    checklist_dict['completed_at'] = checklist_dict['completed_at'].isoformat()
    await db.checklists.insert_one(checklist_dict)
    
    # Invalidate dashboard cache so new machine additions show immediately
    await invalidate_cache()
    
    return ChecklistResponse(**checklist.dict())

@app.get("/api/dashboard/stats")
async def get_dashboard_stats():
    """ULTRA-FAST cached dashboard stats - returns in <50ms"""
    return await get_cached_stats(db)

# ---- Face ID / fingerprint login (WebAuthn passkeys) ----

try:
    from webauthn import (
        generate_registration_options, verify_registration_response,
        generate_authentication_options, verify_authentication_response,
    )
    from webauthn.helpers import (
        options_to_json, parse_registration_credential_json, parse_authentication_credential_json,
    )
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement,
    )
    import json as _pk_json
    import base64 as _pk_b64
    PASSKEYS_AVAILABLE = True
except ImportError:
    PASSKEYS_AVAILABLE = False

PASSKEY_RP_ID = os.environ.get("PASSKEY_RP_ID", "abreys.app")
PASSKEY_ORIGIN = os.environ.get("PASSKEY_ORIGIN", "https://abreys.app")
PASSKEY_RP_NAME = "Abreys Day to Day Work App"

def _pk_b64u_decode(s: str) -> bytes:
    return _pk_b64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

def _pk_challenge_from_credential(credential: dict) -> str:
    """Pull the challenge (b64url string) out of the signed clientDataJSON."""
    cdj = credential.get("response", {}).get("clientDataJSON", "")
    data = _pk_json.loads(_pk_b64u_decode(cdj).decode("utf-8"))
    return data.get("challenge", "")

async def _pk_store_challenge(challenge_b64u: str, purpose: str, employee_number: str = None):
    await db.webauthn_challenges.insert_one({
        "challenge": challenge_b64u,
        "purpose": purpose,
        "employee_number": employee_number,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })

async def _pk_consume_challenge(challenge_b64u: str, purpose: str):
    doc = await db.webauthn_challenges.find_one_and_delete(
        {"challenge": challenge_b64u, "purpose": purpose}
    )
    if not doc:
        return None
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(doc["created_at"])
        if age > timedelta(minutes=10):
            return None
    except (KeyError, ValueError):
        return None
    return doc

class PasskeyRegisterOptionsRequest(BaseModel):
    employee_number: str

class PasskeyRegisterVerifyRequest(BaseModel):
    employee_number: str
    credential: dict

class PasskeyLoginVerifyRequest(BaseModel):
    credential: dict

@app.post("/api/auth/passkey/register-options")
async def passkey_register_options(req: PasskeyRegisterOptionsRequest):
    """Start Face ID setup for a logged-in employee."""
    if not PASSKEYS_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face ID login is not available on this server yet")
    employee = await db.staff.find_one(
        {"employee_number": req.employee_number, "active": True}, {"_id": 0}
    )
    if not employee:
        raise HTTPException(status_code=401, detail="Invalid employee number or account inactive")
    opts = generate_registration_options(
        rp_id=PASSKEY_RP_ID,
        rp_name=PASSKEY_RP_NAME,
        user_id=req.employee_number.encode("utf-8"),
        user_name=req.employee_number,
        user_display_name=employee.get("name") or req.employee_number,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    options = _pk_json.loads(options_to_json(opts))
    await _pk_store_challenge(options["challenge"], "register", req.employee_number)
    return options

@app.post("/api/auth/passkey/register-verify")
async def passkey_register_verify(req: PasskeyRegisterVerifyRequest):
    """Finish Face ID setup: verify and save the new passkey."""
    if not PASSKEYS_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face ID login is not available on this server yet")
    challenge_b64u = _pk_challenge_from_credential(req.credential)
    ch = await _pk_consume_challenge(challenge_b64u, "register")
    if not ch or ch.get("employee_number") != req.employee_number:
        raise HTTPException(status_code=400, detail="Face ID setup expired — please try again")
    try:
        ver = verify_registration_response(
            credential=parse_registration_credential_json(_pk_json.dumps(req.credential)),
            expected_challenge=_pk_b64u_decode(challenge_b64u),
            expected_rp_id=PASSKEY_RP_ID,
            expected_origin=PASSKEY_ORIGIN,
            require_user_verification=True,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Face ID setup failed: {str(e)}")
    cred_id_b64u = _pk_b64.urlsafe_b64encode(ver.credential_id).decode().rstrip("=")
    await db.passkeys.update_one(
        {"credential_id": cred_id_b64u},
        {"$set": {
            "credential_id": cred_id_b64u,
            "public_key": _pk_b64.b64encode(ver.credential_public_key).decode(),
            "sign_count": ver.sign_count,
            "employee_number": req.employee_number,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    return {"success": True}

@app.post("/api/auth/passkey/login-options")
async def passkey_login_options():
    """Start a Face ID sign-in."""
    if not PASSKEYS_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face ID login is not available on this server yet")
    opts = generate_authentication_options(
        rp_id=PASSKEY_RP_ID,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    options = _pk_json.loads(options_to_json(opts))
    await _pk_store_challenge(options["challenge"], "login")
    return options

@app.post("/api/auth/passkey/login-verify")
async def passkey_login_verify(req: PasskeyLoginVerifyRequest):
    """Finish a Face ID sign-in: verify the passkey and log the employee in."""
    if not PASSKEYS_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face ID login is not available on this server yet")
    challenge_b64u = _pk_challenge_from_credential(req.credential)
    ch = await _pk_consume_challenge(challenge_b64u, "login")
    if not ch:
        raise HTTPException(status_code=400, detail="Sign-in expired — please try again")
    cred_id = (req.credential.get("id") or "").rstrip("=")
    passkey = await db.passkeys.find_one({"credential_id": cred_id}, {"_id": 0})
    if not passkey:
        raise HTTPException(status_code=401, detail="This phone isn't set up for Face ID login — sign in with your employee number and set it up")
    try:
        ver = verify_authentication_response(
            credential=parse_authentication_credential_json(_pk_json.dumps(req.credential)),
            expected_challenge=_pk_b64u_decode(challenge_b64u),
            expected_rp_id=PASSKEY_RP_ID,
            expected_origin=PASSKEY_ORIGIN,
            credential_public_key=_pk_b64.b64decode(passkey["public_key"]),
            credential_current_sign_count=passkey.get("sign_count", 0),
            require_user_verification=True,
        )
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Face ID sign-in failed: {str(e)}")
    await db.passkeys.update_one(
        {"credential_id": cred_id},
        {"$set": {"sign_count": ver.new_sign_count, "last_used_at": datetime.now(timezone.utc).isoformat()}},
    )
    employee = await db.staff.find_one(
        {"employee_number": passkey["employee_number"], "active": True}, {"_id": 0}
    )
    if not employee:
        raise HTTPException(status_code=401, detail="Account inactive")
    return {
        "success": True,
        "employee": {
            "employee_number": employee["employee_number"],
            "name": employee["name"],
            "workshop_control": employee.get("workshop_control", None),
            "admin_control": employee.get("admin_control", None),
            "manager_control": employee.get("manager_control", None),
        },
    }

# ---- Workplan import from the DailyWorkPlan Excel (SharePoint or upload) ----

WORKPLAN_XLSX_FILENAME = os.environ.get("SHAREPOINT_WORKPLAN_FILENAME", "DailyWorkPlanApp.xlsx")

def _wp_norm_header(v):
    """Squash a header cell down to something comparable."""
    return re.sub(r"[^a-z0-9]+", "", str(v or "").lower())


def _wp_time_str(v):
    """A 'HH:MM' out of a time, a datetime, or text like '6:30' / '06:30:00'."""
    from datetime import time as _time
    if v is None or v == "":
        return ""
    if isinstance(v, (datetime, _time)):
        return v.strftime("%H:%M")
    s = str(v).strip()
    m = re.match(r"^(\d{1,2})[:.](\d{2})", s)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return s[:5]


def _wp_find_sheet(wb):
    """The tab holding the plan. The rebuilt workbook calls it 'Work Plan';
    the old one called it 'Main Sheet'. Anything else, fall back to the first
    tab that actually has dates across the top."""
    for want in ("Work Plan", "Main Sheet", "WorkPlan", "Daily Work Plan", "Plan"):
        for nm in wb.sheetnames:
            if _wp_norm_header(nm) == _wp_norm_header(want):
                return wb[nm]
    from datetime import date as _date
    for nm in wb.sheetnames:
        ws = wb[nm]
        for r in range(1, 5):
            dates = sum(
                1 for c in range(1, min(ws.max_column, 200) + 1)
                if isinstance(ws.cell(row=r, column=c).value, (datetime, _date))
            )
            if dates >= 3:
                return ws
    raise ValueError(
        "Couldn't find the work plan tab. Expected 'Work Plan' (or the older "
        "'Main Sheet'). Tabs in the file: " + ", ".join(wb.sheetnames))


# What each heading inside a day block means. Checked longest-first so
# 'Field 1' never gets read as 'Field'.
_WP_DAY_ROLES = [
    ("start", ("starttime", "start", "time", "startt")),
    ("am", ("am", "ammorning", "morning", "amjob")),
    ("pm", ("pm", "pmafternoon", "afternoon", "pmjob")),
    ("dept", ("cropdept", "cropdepartment", "crop", "department", "dept",
              "cropdeptartment")),
    ("field", ("field1", "field2", "field3", "field4", "field", "fields")),
]


def _wp_role_of(heading):
    """Which slot a day-block column heading is, or None."""
    k = _wp_norm_header(heading)
    if not k:
        return None
    for role, keys in _WP_DAY_ROLES:
        if k in keys:
            return role
    # 'field1'..'field9' and anything starting 'field'
    if k.startswith("field"):
        return "field"
    if k.startswith("crop") or k.startswith("depart"):
        return "dept"
    if k.startswith("start"):
        return "start"
    return None


def _parse_workplan_excel(content: bytes, week_start):
    """Parse the Daily Work Plan workbook into app-shaped rows for the week
    beginning week_start (a Monday).

    The sheet's shape has changed three times now, so nothing here is tied to
    a column letter. BOTH layouts read correctly, because the live file and
    the rebuilt one will overlap for a while:

      old:  [Start Time] [AM] [PM]
      new:  [Start] [AM] [PM] [Crop / Dept] [Field 1] [Field 2] [Field 3]

    How it works out which is which:

    * The DATE row is whichever of the top four rows carries the most real
      dates. Each day's block runs from its date column up to the next date
      column, so a 3-column day and a 7-column day both read — including a
      week that mixes them.
    * Inside a block, every column is labelled by its own HEADING (the date
      row or the row under it): Start / AM / PM / Crop / Field. Only if no
      AM heading is found does it fall back to position, which is what the
      old sheet needs (date sits on the AM column, Start Time immediately
      before it).
    * The person columns (Name, Employee No, Machine, Implement, Reports to,
      Notes) are found by heading too, anywhere left of the first date.
      'Daily Checks' is deliberately ignored — the app fills that in itself.
    """
    import openpyxl as _openpyxl
    from datetime import date as _date

    wb = _openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    ws = _wp_find_sheet(wb)

    # --- which row holds the dates ---------------------------------------
    def dates_in_row(r):
        found = {}
        for c in range(1, ws.max_column + 1):
            v = ws.cell(row=r, column=c).value
            if isinstance(v, datetime):
                found.setdefault(v.date(), c)
            elif isinstance(v, _date):
                found.setdefault(v, c)
        return found

    date_row, date_cols = 0, {}
    for r in range(1, 5):
        got = dates_in_row(r)
        if len(got) > len(date_cols):
            date_row, date_cols = r, got
    if not date_cols:
        raise ValueError(
            f"No dates found across the top of the '{ws.title}' tab")

    HEADER_ROW = date_row
    first_date_col = min(date_cols.values())
    ordered_cols = sorted(date_cols.values())

    def head(r, c):
        return ws.cell(row=r, column=c).value

    # Sub-headings (Start / AM / PM / Crop / Field) normally sit on the date
    # row itself; where the days are bannered across row 1 they sit on the row
    # below. Only treat the next row as headings if it really looks like them —
    # otherwise it is the first person's row and must not be skipped.
    probe_to = min(first_date_col + 14, ws.max_column)
    sub_roles = sum(
        1 for c in range(first_date_col, probe_to + 1)
        if _wp_role_of(head(date_row + 1, c))
    )
    SUB_ROW = date_row + 1 if sub_roles >= 2 else date_row

    def heading_text(c):
        """The best heading for a day-block column: its own cell on the date
        row, or the row beneath if that cell is the date itself or blank."""
        v = head(HEADER_ROW, c)
        if isinstance(v, (datetime, _date)) or v in (None, ""):
            v = head(SUB_ROW, c)
        return v

    # --- the person columns, by heading ----------------------------------
    # Look on the date row and the one under it, so a workbook that banners
    # the days on row 1 and heads the setup columns on row 2 still reads.
    headings = {}
    for c in range(1, first_date_col):
        for r in (HEADER_ROW, SUB_ROW, 1, 2):
            key = _wp_norm_header(head(r, c))
            if key and key not in headings:
                headings[key] = c

    def heading_col(names, what, required=True):
        for n in names:
            c = headings.get(_wp_norm_header(n))
            if c:
                return c
        if not required:
            return None
        shown = []
        for c in range(1, first_date_col):
            for r in (HEADER_ROW, SUB_ROW, 1, 2):
                v = head(r, c)
                if v not in (None, ""):
                    shown.append(str(v))
                    break
        raise ValueError(
            f"Couldn't find the '{what}' column in the '{ws.title}' tab. "
            f"Headings found: " + ", ".join(shown))

    col_name = heading_col(["Name", "Employee", "Employee Name"], "Name")
    col_number = heading_col(
        ["Employee No", "Employee Number", "Employee No.", "Emp No", "No"],
        "Employee No", required=False)
    col_vehicle = heading_col(["Machine", "Vehicle"], "Machine")
    col_implement = heading_col(
        ["Implement", "Implements", "Attachment"], "Implement", required=False)
    col_manager = heading_col(
        ["Reports to", "Reportable to on the Day", "Reportable to", "Reporting to",
         "Manager", "Mgr"], "manager", required=False)
    # Added 13 Oct: a gang working under one manager, so the costings can be
    # read by team as well as by manager.
    col_team = heading_col(["Team", "Gang", "Group"], "Team", required=False)
    col_notes = heading_col(
        ["Notes", "Field and Jobs", "Field & Jobs", "Fields and Jobs",
         "Field/Jobs", "Comments"], "Notes", required=False)
    # Older sheets carried ONE start time per person rather than one per day.
    col_start_person = None
    if col_name and first_date_col > 1:
        c = headings.get(_wp_norm_header("Start Time")) or headings.get("start")
        col_start_person = c

    # --- work out each day's block ---------------------------------------
    week = [week_start + timedelta(days=i) for i in range(7)]
    if not any(d in date_cols for d in week):
        all_dates = sorted(date_cols)
        span = (f" (the file covers {all_dates[0].strftime('%d %b %Y')} to "
                f"{all_dates[-1].strftime('%d %b %Y')})")
        raise ValueError(
            f"No columns found for the week beginning "
            f"{week_start.strftime('%d %b %Y')}{span}")

    def day_block(c):
        """{'start','am','pm','dept','fields'} column numbers for the day whose
        date sits at column c."""
        after = [x for x in ordered_cols if x > c]
        stop = after[0] if after else min(c + 7, ws.max_column + 1)
        block = {"start": None, "am": None, "pm": None, "dept": None, "fields": []}

        for cc in range(c, stop):
            role = _wp_role_of(heading_text(cc))
            if role == "field":
                block["fields"].append(cc)
            elif role and block.get(role) is None:
                block[role] = cc

        if block["am"] is None:
            # No headings to go on — the OLD sheet. The date sits on the AM
            # column, PM is the next one, and a Start Time column sits
            # immediately BEFORE the date (that's how the day banners merge).
            block["am"] = c
            pm = c + 1
            if block["pm"] is None and pm <= ws.max_column and (pm < stop or not after):
                block["pm"] = pm
            if c - 1 >= 1 and _wp_norm_header(head(HEADER_ROW, c - 1)) == "starttime":
                block["start"] = c - 1
        elif block["start"] is None:
            # Headed block, but the Start column sits outside it (before the
            # date) — same trick as the old sheet.
            if c - 1 >= 1 and _wp_role_of(heading_text(c - 1)) == "start":
                block["start"] = c - 1
        return block

    blocks = {d: day_block(date_cols[d]) for d in week if d in date_cols}
    FIRST_PERSON_ROW = max(SUB_ROW, HEADER_ROW) + 1

    def cellv(r, c):
        if not c:
            return ""
        v = ws.cell(row=r, column=c).value
        if v is None:
            return ""
        if isinstance(v, float) and v == int(v):
            return str(int(v))
        return str(v).strip()

    rows = []
    for r in range(FIRST_PERSON_ROW, ws.max_row + 1):
        name = cellv(r, col_name)
        if not name:
            continue
        days = []
        has_job = False
        first_time = ""
        for d in week:
            b = blocks.get(d) or {}
            am = cellv(r, b.get("am"))
            pm = cellv(r, b.get("pm"))
            dept = cellv(r, b.get("dept"))
            fields = []
            for fc in b.get("fields") or []:
                f = cellv(r, fc)
                if f and f not in fields:
                    fields.append(f)
            t_c = b.get("start")
            start = _wp_time_str(ws.cell(row=r, column=t_c).value) if t_c else ""
            if am or pm:
                has_job = True
            if start and not first_time:
                first_time = start
            days.append({
                "am": {"job": am, "color_id": None} if am else None,
                "pm": {"job": pm, "color_id": None} if pm else None,
                "start": start,
                # new in v7.1 — what the costings page needs
                "department": dept,
                "fields": fields,
            })
        if not has_job:
            continue  # only import people with work this week
        if not first_time and col_start_person:
            # Older one-time-per-person sheet: use it for every day
            first_time = _wp_time_str(ws.cell(row=r, column=col_start_person).value)
            if first_time:
                for d_entry in days:
                    d_entry["start"] = first_time
        number = cellv(r, col_number)
        if number and not re.match(r"^[0-9]+[A-Za-z]?$", number):
            number = ""  # a stale '#N/A' or a formula Excel never calculated
        rows.append({
            "id": str(uuid.uuid4()),
            "employee_name": name,
            "employee_number": number,
            "vehicle": cellv(r, col_vehicle),
            "implement": cellv(r, col_implement),
            "manager": cellv(r, col_manager),
            "team": cellv(r, col_team),
            # Kept for the editor and anything reading the old shape; the day's
            # own time is what the app shows
            "start_time": first_time,
            "notes": cellv(r, col_notes),
            "group_color": None,
            "left": False,
            "days": days,
        })
    return rows


def _match_vehicles_to_assets(rows, assets):
    """Where a vehicle from the Excel clearly matches a machine on the
    checklist machine list, rename it to the checklist's naming so daily
    checks can be cross-referenced later. Ambiguous or numeric-only
    vehicles are left as typed."""
    NO_MATCH = {"", "n/a", "na", "own", "qwn", "own transport", "-"}
    # Words that describe a TYPE of machine, not a particular one — someone
    # down as "Forklift" drives whichever forklift, so never rename these to
    # a specific machine off the checklist list.
    GENERIC = {
        "forklift", "forklifts", "forklift - s", "tractor", "tractors",
        "telehandler", "loader", "loadall", "digger", "lorry", "van", "car",
        "hire", "hire forklift", "hire tractor", "hire trailer", "trailer",
        "sprayer", "harvester", "mewp", "hgv",
    }
    labels = []
    for a in assets:
        nm = (a.get("name") or "").strip()
        mk = (a.get("make") or "").strip()
        # Don't repeat the make when the name already carries it
        # (e.g. make "Hire Forklift" + name "Hire Forklift")
        if not mk or mk.lower() == nm.lower() or nm.lower().startswith(mk.lower()):
            full = nm or mk
        else:
            full = f"{mk} {nm}".strip()
        labels.append((full.lower(), nm.lower(), full))
    matched = 0
    for row in rows:
        v = (row.get("vehicle") or "").strip()
        vl = v.lower()
        if vl in NO_MATCH or not v:
            continue
        if vl in GENERIC:
            continue  # a category, not a specific machine — leave as typed
        # exact match against "Make Name" or just Name
        exact = [full for fl, nl, full in labels if fl == vl or nl == vl]
        if len(exact) >= 1:
            row["vehicle"] = exact[0]
            matched += 1
            continue
        # distinctive word (not just a number): unique substring match
        if not v.replace(" ", "").isdigit() and len(v) >= 4:
            subs = [full for fl, nl, full in labels if vl in fl]
            if len(subs) == 1:
                row["vehicle"] = subs[0]
                matched += 1
    return matched


def _wp_name_key(s):
    """A name squashed for comparison. The work plan and the Name List
    disagree about spaces after hyphens ('Adelin- Gabriel Iovu' vs
    'Adelin-GabrielIovu'), so neither spaces nor hyphens count."""
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


async def _fill_workplan_numbers(rows):
    """Employee No on the sheet is a formula, so if Excel hasn't saved a
    calculated value the cell reads blank. The number is THE join to Go2Clock
    and payroll, so fill any blanks from the Name List here. Never overwrite a
    number that is on the sheet, and never guess where a squashed name matches
    two people."""
    staff = await db.staff.find({}, {"_id": 0, "name": 1, "employee_number": 1}).to_list(length=5000)
    by_key = {}
    for s in staff:
        k = _wp_name_key(s.get("name"))
        if not k:
            continue
        by_key.setdefault(k, set()).add(str(s.get("employee_number") or "").strip())
    filled, unknown = 0, []
    for row in rows:
        if row.get("employee_number"):
            continue
        nums = by_key.get(_wp_name_key(row.get("employee_name")))
        nums = {n for n in (nums or set()) if n}
        if len(nums) == 1:
            row["employee_number"] = next(iter(nums))
            filled += 1
        else:
            unknown.append(row.get("employee_name"))
    return filled, unknown


def _fetch_workplan_from_sharepoint() -> bytes:
    """Download the current DailyWorkPlan workbook from SharePoint. Raises on
    any failure so the caller can decide what to tell the user."""
    site_id = sharepoint_auto_sync._get_site_id()
    drive_id = sharepoint_auto_sync._get_drive_id(site_id)
    item_id = sharepoint_auto_sync._find_file(drive_id, WORKPLAN_XLSX_FILENAME)
    return sharepoint_auto_sync._download_file(drive_id, item_id)


async def _import_workplan(content: bytes, source: str) -> dict:
    """Parse the workbook and publish this week's plan. Raises ValueError with
    a plain-English message if the workbook can't be used — callers turn that
    into either an HTTP error or a log line. Nothing is written unless the
    parse produced rows, so a bad or empty workbook leaves the live plan
    alone rather than wiping it."""
    from zoneinfo import ZoneInfo
    uk_today = datetime.now(ZoneInfo("Europe/London")).date()
    week_start = uk_today - timedelta(days=uk_today.weekday())  # Monday

    try:
        rows = _parse_workplan_excel(content, week_start)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Couldn't read that Excel file: {str(e)}")

    if not rows:
        raise ValueError("No people with jobs found for this week in the Excel file")

    assets = await db.assets.find(
        {"retired": {"$ne": True}}, {"_id": 0, "name": 1, "make": 1}).to_list(length=5000)
    vehicles_matched = _match_vehicles_to_assets(rows, assets)
    numbers_filled, numbers_unknown = await _fill_workplan_numbers(rows)

    # Next week too, if the spreadsheet has columns for it. Without this the
    # men can only ever see the rest of the current week — and on a Sunday
    # that means today and nothing else.
    next_start = week_start + timedelta(days=7)
    try:
        next_rows = _parse_workplan_excel(content, next_start)
        _match_vehicles_to_assets(next_rows, assets)
        await _fill_workplan_numbers(next_rows)
    except Exception as e:
        logger.info(f"No next week in the workplan file ({next_start}): {e}")
        next_rows = []

    ws_iso = week_start.isoformat()
    now = datetime.now(timezone.utc).isoformat()

    # Archive the previous week's draft if the week is changing (same as manual save)
    existing = await db.workplan.find_one({"key": "current"}, {"_id": 0})
    if existing and existing.get("week_start") and existing.get("week_start") != ws_iso:
        old_rows = existing.get("draft_rows", [])
        if old_rows:
            await db.workplan_archive.update_one(
                {"week_start": existing["week_start"]},
                {"$set": {"week_start": existing["week_start"], "rows": old_rows, "archived_at": now}},
                upsert=True,
            )

    await db.workplan.update_one(
        {"key": "current"},
        {"$set": {
            "week_start": ws_iso,
            "draft_rows": rows,
            "published_rows": rows,
            "published_week_start": ws_iso,
            "published_at": now,
            "imported_from_excel_at": now,
            "import_source": source,
            # kept separate from the current week so the editor's Publish,
            # which only deals with draft_rows, never disturbs it
            "next_week_start": next_start.isoformat() if next_rows else None,
            "next_published_rows": next_rows,
        }},
        upsert=True,
    )
    return {
        "success": True,
        "week_start": ws_iso,
        "people": len(rows),
        "vehicles_matched": vehicles_matched,
        # how much of this import can actually be costed
        "with_number": sum(1 for r in rows if r.get("employee_number")),
        "numbers_filled_from_name_list": numbers_filled,
        "names_not_on_name_list": sorted(set(n for n in numbers_unknown if n))[:40],
        "with_department": sum(
            1 for r in rows if any((d or {}).get("department") for d in r.get("days", []))),
        "with_field": sum(
            1 for r in rows if any((d or {}).get("fields") for d in r.get("days", []))),
        "source": source,
        "published_at": now,
        # so the manager can see at a glance whether next week came through
        "next_week_start": next_start.isoformat() if next_rows else None,
        "next_people": len(next_rows),
    }


@app.post("/api/workplan/sync-from-excel")
async def sync_workplan_from_excel(file: UploadFile = File(None)):
    """Update the workplan from the DailyWorkPlan Excel. If a file is
    uploaded, use it; otherwise fetch the latest copy from SharePoint
    (same connection as the staff/assets sync). Imports the current week
    and publishes it immediately."""
    if file is not None and file.filename:
        content = await file.read()
        source = f"uploaded file ({file.filename})"
    else:
        try:
            content = _fetch_workplan_from_sharepoint()
            source = f"SharePoint ({WORKPLAN_XLSX_FILENAME})"
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail=f"Couldn't fetch {WORKPLAN_XLSX_FILENAME} from SharePoint ({str(e)}). "
                       "You can drag the Excel file into the box instead.",
            )

    try:
        return await _import_workplan(content, source)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

# ---- Tractor Utilisation (telematics export, uploaded by a manager) ----

# Below this many hours in the period, a machine's percentages tell you
# nothing useful, so it's listed separately rather than topping the idle table
TRACTOR_LOW_HOURS = 10.0


def _tractor_num(v):
    """A number out of whatever the export put in the cell."""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return 0.0


def _tractor_date(v):
    """'15/09/2026, 23:59:59' -> '15/09/2026'; a real date -> dd/mm/yyyy."""
    from datetime import date as _date
    if v in (None, ""):
        return ""
    if isinstance(v, (datetime, _date)):
        return v.strftime("%d/%m/%Y")
    return str(v).split(",")[0].strip()


def _tractor_read_table(raw: bytes, filename: str):
    """Return (header, rows) from either a spreadsheet or a CSV. Kept as raw
    lists rather than dicts because the John Deere Machine Analyzer export
    repeats column names ('Utilization Working' twice, 'Unit' six times),
    which a dict reader would silently collapse."""
    is_xlsx = filename.lower().endswith((".xlsx", ".xlsm", ".xltx")) or raw[:2] == b"PK"
    if is_xlsx:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        ws = wb[wb.sheetnames[0]]
        table = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        # Skip any blank or title lines above the real header
        while table and not any(
            isinstance(c, str) and c.strip().lower() in
            ("machine", "nickname", "name", "machine name") for c in table[0]
        ):
            if len(table) == 1:
                break
            table.pop(0)
        if not table:
            return [], []
        return [("" if c is None else str(c).strip()) for c in table[0]], table[1:]

    import csv as _csv
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    table = [r for r in _csv.reader(io.StringIO(text))]
    if not table:
        return [], []
    return [c.strip() for c in table[0]], table[1:]


def _tractor_col(header, rows, names, prefer_unit=None):
    """Index of the first matching column. Where a name appears more than once
    (the Machine Analyzer gives hours AND percent under the same heading) the
    one whose neighbouring 'Unit' column reads e.g. 'hr' wins, so we always
    take hours rather than percentages."""
    lower = [h.strip().lower() for h in header]
    for want in names:
        hits = [i for i, h in enumerate(lower) if h == want.strip().lower()]
        if not hits:
            continue
        if prefer_unit and len(hits) > 1:
            for i in hits:
                unit_i = i + 1
                if unit_i < len(lower) and lower[unit_i] == "unit":
                    for r in rows[:5]:
                        if unit_i < len(r) and str(r[unit_i]).strip().lower() == prefer_unit:
                            return i
        return hits[0]
    return None


@app.post("/api/tractor-utilisation/upload")
async def upload_tractor_utilisation(file: UploadFile = File(...)):
    """Parse and save the tractor utilisation report. Takes either the John
    Deere Machine Analyzer spreadsheet export (.xlsx — Machine, Model,
    Engine Hours Lifetime/Period, Utilization Working/Transport/Idle, with
    Start/End Date) or the older CSV (Nickname, Model, Idle (h), Working (h),
    Transport (h), Total Hours). Columns are matched by NAME, so column order
    doesn't matter."""
    raw = await file.read()
    header, table = _tractor_read_table(raw, file.filename or "")
    if not header:
        raise HTTPException(status_code=400, detail="That file has no readable header row.")

    i_name = _tractor_col(header, table, ["Machine", "Nickname", "Machine Name", "Name"])
    i_model = _tractor_col(header, table, ["Model"])
    i_work = _tractor_col(header, table, ["Utilization Working", "Utilisation Working", "Working (h)", "Working"], prefer_unit="hr")
    i_trans = _tractor_col(header, table, ["Utilization Transport", "Utilisation Transport", "Transport (h)", "Transport"], prefer_unit="hr")
    i_idle = _tractor_col(header, table, ["Utilization Idle", "Utilisation Idle", "Idle (h)", "Idle"], prefer_unit="hr")
    i_period = _tractor_col(header, table, ["Engine Hours Period"], prefer_unit="hr")
    i_life = _tractor_col(header, table, ["Engine Hours Lifetime"], prefer_unit="hr")
    i_total = _tractor_col(header, table, ["Total Hours"], prefer_unit="hr")
    i_start = _tractor_col(header, table, ["Start Date", "Report Start Date"])
    i_end = _tractor_col(header, table, ["End Date", "Report End Date"])

    if i_name is None or (i_work is None and i_total is None):
        raise HTTPException(
            status_code=400,
            detail="Couldn't find the columns I need. Expected either the Machine Analyzer "
                   "export (Machine, Model, Utilization Working / Transport / Idle) or the "
                   "older CSV (Nickname, Working (h), Transport (h), Idle (h), Total Hours). "
                   "Found: " + ", ".join(h for h in header if h)[:400],
        )

    def cell(row, idx):
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    rows = []
    report_start = ""
    report_end = ""
    for r in table:
        if not r:
            continue
        nick = str(cell(r, i_name) or "").strip()
        if not nick or nick in ("---", "None"):
            continue
        work = _tractor_num(cell(r, i_work))
        trans = _tractor_num(cell(r, i_trans))
        idle = _tractor_num(cell(r, i_idle))
        period = _tractor_num(cell(r, i_period))
        life = _tractor_num(cell(r, i_life))
        # Total is the three states added up, which is what the export's own
        # percentages are worked out from. Engine hours for the period are
        # carried separately (they run a shade higher).
        total = round(work + trans + idle, 2)
        if total == 0:
            total = _tractor_num(cell(r, i_total))
        if work == 0 and trans == 0 and idle == 0 and total == 0 and period == 0:
            continue
        if not report_start:
            report_start = _tractor_date(cell(r, i_start))
        if not report_end:
            report_end = _tractor_date(cell(r, i_end))
        rows.append({
            "nickname": nick,
            "model": str(cell(r, i_model) or "").strip(),
            "idle_h": round(idle, 1),
            "working_h": round(work, 1),
            "transport_h": round(trans, 1),
            "total_h": round(total, 1),
            "engine_h": round(period, 1),
            "lifetime_h": round(life, 1),
            "idle_pct": round(idle / total * 100) if total else 0,
            "working_pct": round(work / total * 100) if total else 0,
            # A machine that barely ran has meaningless percentages — 69% idle
            # of 2.6 hours isn't a problem worth chasing, so these drop to the
            # bottom of the list rather than heading it
            "low_hours": total < TRACTOR_LOW_HOURS,
        })

    if not rows:
        raise HTTPException(status_code=400, detail="No machine rows found in that file.")

    # Worst idling first; barely-used machines kept together at the bottom
    rows.sort(key=lambda x: (0 if x["low_hours"] else 1, x["idle_pct"], x["idle_h"]), reverse=True)
    doc = {
        "rows": rows,
        "report_start_date": report_start,
        "report_end_date": report_end,
        "machine_count": len(rows),
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.tractor_utilisation.delete_many({})
    await db.tractor_utilisation.insert_one({**doc})
    return doc

@app.get("/api/tractor-utilisation")
async def get_tractor_utilisation():
    """The latest saved tractor utilisation report."""
    doc = await db.tractor_utilisation.find_one({}, {"_id": 0})
    return doc or {"rows": [], "report_end_date": None, "machine_count": 0, "uploaded_at": None}

@app.get("/api/farm/crop-areas")
async def get_farm_crop_areas(year: int = 2027):
    """Our crop areas for a given year, parsed from the FieldPlan app's
    'Our crop areas — <year>' section (the local copy synced daily)."""
    import re as _re
    if not os.path.exists(FIELDPLAN_PATH):
        try:
            await download_fieldplan()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"FieldPlan not available: {str(e)}")
    with open(FIELDPLAN_PATH, "r", encoding="utf-8", errors="replace") as f:
        html = f.read()
    # Locate the section heading (em dash or hyphen between title and year)
    m = _re.search(rf"Our crop areas\s*[—-]\s*{year}\s*</h2>", html)
    if not m:
        raise HTTPException(status_code=404, detail=f"No crop areas found for {year}")
    seg = html[m.end():]
    # Stop at the next section heading, and before the partner-farmed list
    for marker in ('<div class="sh"', 'Partner-farmed'):
        end = seg.find(marker)
        if end != -1:
            seg = seg[:end]
    crops = []
    for cm in _re.finditer(
        r'background:\s*(#[0-9A-Fa-f]{3,6})"></div>'
        r'<span[^>]*>([^<]+)</span>'
        r'<span[^>]*>([\d,\.]+)\s*ha</span>',
        seg,
    ):
        color, name, ha = cm.group(1), cm.group(2).strip(), cm.group(3).replace(",", "")
        # Belt-and-braces: never count partner-farmed crops as ours
        if "rllong" in name.lower():
            continue
        try:
            ha_val = float(ha)
        except ValueError:
            continue
        crops.append({"name": name, "ha": round(ha_val, 1), "color": color})
    crops.sort(key=lambda c: -c["ha"])

    # Last-year comparison: computed from the FieldPlan's embedded field data
    # using the same "is it ours?" rules as the FieldPlan itself (verified to
    # reproduce its published figures exactly).
    prev_year = year - 1
    prev_crops = {}
    prev_total = 0.0
    try:
        import json as _json
        fi = html.find("const F=[")
        if fi != -1:
            fields = _json.loads(html[fi + len("const F="):html.find("];", fi) + 1])
            VEG = ["Potatoes", "Salad Potatoes", "Seed Potatoes", "Carrots", "Parsnips", "Onions"]
            NEVER = ["Uncropped", "Carbon Trees", "Solar", "Chickens", "Pheasants"]
            SOL = ["Potatoes", "Salad Potatoes", "Seed Potatoes"]

            def _gc(fld, y):
                return (fld.get("history", {}).get(y, "") if y <= "2026"
                        else fld.get("plan", {}).get(y, ""))

            def _is_ours(fld, y):
                c = _gc(fld, y)
                if not c or c in NEVER or c == "Pigs":
                    return False
                e = fld.get("estate", "")
                if c in ("Grass", "Woodland", "CS MT"):
                    return e in ("Wretham", "Edwardstone/Borehouse")
                if c == "ELS/HLS":
                    return e == "Wretham" and y < "2027"
                if e == "Rackham Farms":
                    return c in SOL
                if e == "Euston":
                    if c in ("Maize", "Euston Rye", "Sugarbeet", "Veg (RLLONG)"):
                        return False
                    return True if y >= "2027" else (c in VEG)
                if e == "Pickenham":
                    return c in VEG or c == "Rye A"
                if e == "Blakeney" or e == "Gooderham":
                    return c in VEG
                if e == "Beard":
                    return c == "Seed Potatoes"
                if e in ("Warren", "David Hill"):
                    return c in VEG or c == "Seed Potatoes"
                if e in ("Chandler", "Wretham", "Edwardstone/Borehouse"):
                    return True
                if c == "Maize":
                    return e in ("Wretham", "Chandler")
                return True

            py = str(prev_year)
            for fld in fields:
                if _is_ours(fld, py):
                    c = _gc(fld, py)
                    if "rllong" in c.lower():
                        continue
                    prev_crops[c] = prev_crops.get(c, 0) + (fld.get("ha") or 0)
            prev_crops = {c: round(h, 1) for c, h in prev_crops.items()}
            prev_total = round(sum(prev_crops.values()), 1)
    except Exception:
        prev_crops = {}
        prev_total = 0.0

    return {
        "year": year,
        "crops": crops,
        "total_ha": round(sum(c["ha"] for c in crops), 1),
        "prev_year": prev_year,
        "prev_crops": prev_crops,
        "prev_total_ha": prev_total,
    }

# ---- Link to the Abreys Stock Control app (Railway, stock.abreys.app) ----
STOCK_API_BASE = os.environ.get(
    "STOCK_API_BASE", "https://stock.abreys.app/api"
)

@app.get("/api/stock/summary")
async def get_stock_summary():
    """Live summary pulled from the Abreys Stock Control app:
    store utilisation per shed (grouped by crop) and grader throughput."""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as hc:
            sheds_r, zones_r = await asyncio.gather(
                hc.get(f"{STOCK_API_BASE}/sheds"),
                hc.get(f"{STOCK_API_BASE}/zones"),
            )
            sheds_r.raise_for_status()
            zones_r.raise_for_status()
            sheds = sheds_r.json()
            zones = zones_r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Stock app unreachable: {str(e)}")

    stores = []
    for shed in sheds:
        shed_zones = [z for z in zones if z.get("shed_id") == shed.get("id")]
        total = sum((z.get("total_quantity") or 0) for z in shed_zones)
        occupied = len([z for z in shed_zones if (z.get("total_quantity") or 0) > 0])
        utilization = round(occupied / len(shed_zones) * 100) if shed_zones else 0
        stores.append({
            "name": shed.get("name") or "",
            "crop_type": shed.get("crop_type") or "",
            "zones": len(shed_zones),
            "occupied_zones": occupied,
            "total_stock": round(total, 1),
            "utilization": utilization,
        })

    # Grader stats — the same feed the stock app's Lines Overview page uses:
    # per grader, the current session (T/H, tonnes in/out, waste, efficiency,
    # staff, hours) and all-time statistics.
    graders = []
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as hc:
            g_r = await hc.get(f"{STOCK_API_BASE}/grader-stats")
            if g_r.status_code == 200 and isinstance(g_r.json(), list):
                graders = g_r.json()
    except Exception:
        graders = []

    return {"stores": stores, "graders": graders}

# ---- Job and Crop/Department lists (Name List.xlsx -> Departments tab) ----
#
# Matthew maintains both lists on the spreadsheet, so they come across with
# the hourly Name List sync rather than being typed into the app. Add a job
# there and it's on everyone's phone within the hour.

async def _save_job_lists(fetch_if_empty: bool = True):
    """Store whatever the last Name List sync read off the Departments tab.
    An empty read means the tab was missing or unreadable — the lists
    already stored are left alone rather than being wiped.

    `last_lists` lives in memory on the running instance, so a deploy wipes
    it and it only refills when the hourly sync next runs. On a day of
    several deploys that meant the lists were never stored at all, which is
    exactly what happened: job-lists sat empty with updated_at null while the
    parser itself was working perfectly. So if there is nothing in memory,
    go and read the Departments tab directly rather than give up."""
    lists = getattr(sharepoint_auto_sync, "last_lists", None) or {}
    jobs = lists.get("jobs") or []
    depts = lists.get("departments") or []

    if not jobs and not depts and fetch_if_empty:
        try:
            _staff, fresh = await asyncio.to_thread(
                sharepoint_auto_sync._fetch_and_parse_staff)
            sharepoint_auto_sync.last_lists = fresh
            jobs = fresh.get("jobs") or []
            depts = fresh.get("departments") or []
            logger.info("Job lists read straight from the Departments tab: "
                        "%d jobs, %d departments", len(jobs), len(depts))
        except Exception as e:
            logger.warning("Couldn't read the Departments tab directly: %s", e)

    if not jobs and not depts:
        return {"saved": False, "reason": "nothing read from the Departments tab"}
    now = datetime.now(timezone.utc).isoformat()
    await db.job_lists.update_one(
        {"key": "current"},
        {"$set": {"jobs": jobs, "departments": depts, "updated_at": now}},
        upsert=True,
    )
    logger.info(f"Job lists updated: {len(jobs)} jobs, {len(depts)} crop/departments")
    return {"saved": True, "jobs": len(jobs), "departments": len(depts)}


@app.get("/api/job-lists")
async def get_job_lists():
    """The Job and Crop/Department lists for the job record page."""
    doc = await db.job_lists.find_one({"key": "current"}, {"_id": 0})
    return doc or {"jobs": [], "departments": [], "updated_at": None}


@app.post("/api/admin/job-lists/refresh")
async def refresh_job_lists():
    """Re-read the Departments tab now instead of waiting for the hour."""
    try:
        _, lists = await asyncio.to_thread(sharepoint_auto_sync._fetch_and_parse_staff)
        sharepoint_auto_sync.last_lists = lists
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Couldn't read Name List.xlsx: {e}")
    saved = await _save_job_lists()
    return {**saved, "jobs_list": lists.get("jobs", []),
            "departments_list": lists.get("departments", [])}


# ---- John Deere telematics (daily hours + fuel per machine) ----------------
#
# Power Automate drops each morning's Utilization email into the SharePoint
# "Telematics Inbox" as .html. The email holds a DOWNLOAD LINK, not an
# attachment, so we pull the link out here and fetch the CSV ourselves.
# Links expire after 7 days, so a failure needs to be visible, not silent.

async def _process_telematics_file(drive_id, item):
    """One saved email -> machine-day records. Returns a status dict."""
    name = item["name"]
    try:
        raw = await asyncio.to_thread(sharepoint_auto_sync.read_file, drive_id, item["id"])
        html = raw.decode("utf-8", errors="replace")
        url = tele.extract_csv_url(html)
        if not url:
            return {"name": name, "status": "no_link",
                    "message": "No CSV download link found in that email"}

        text = await asyncio.to_thread(tele.fetch_csv, url)
        rows, report_date, skipped = tele.parse_utilization_csv(text)
        if not rows:
            return {"name": name, "status": "empty",
                    "message": f"No machine moved that day ({skipped} stood still)",
                    "date": report_date}

        now = datetime.now(timezone.utc).isoformat()
        ops = []
        for r in rows:
            if not r.get("date") or not r.get("serial"):
                continue
            ops.append(UpdateOne(
                {"serial": r["serial"], "date": r["date"]},
                {"$set": {**r, "source_file": name, "loaded_at": now}},
                upsert=True,
            ))
        if ops:
            await db.machine_days.bulk_write(ops, ordered=False)
        return {"name": name, "status": "ok", "date": report_date,
                "machines": len(ops), "stood_still": skipped,
                "message": f"{len(ops)} machines for {report_date}"}
    except Exception as e:
        logger.error(f"Telematics {name}: {e}")
        return {"name": name, "status": "error", "message": str(e)[:300]}


async def _run_telematics_ingest(force: bool = False):
    """Read anything new in the Telematics Inbox. Files already done are
    skipped unless force=True."""
    try:
        drive_id, items = await asyncio.to_thread(
            sharepoint_auto_sync.list_folder, tele.TELEMATICS_FOLDER)
    except Exception as e:
        logger.warning(f"Telematics inbox unreachable: {e}")
        return {"success": False, "message": f"Couldn't read the Telematics Inbox: {e}",
                "results": []}

    done = set()
    if not force:
        async for d in db.telematics_files.find({"status": "ok"}, {"_id": 0, "name": 1}):
            done.add(d["name"])

    results = []
    for item in items:
        if not item["name"].lower().endswith((".html", ".htm")):
            continue
        if item["name"] in done:
            continue
        res = await _process_telematics_file(drive_id, item)
        res["processed_at"] = datetime.now(timezone.utc).isoformat()
        await db.telematics_files.update_one(
            {"name": res["name"]}, {"$set": res}, upsert=True)
        results.append(res)

    await _link_telematics_machines()

    ok = sum(1 for r in results if r["status"] == "ok")
    if results:
        await db.sync_logs.insert_one({
            "type": "scheduled_telematics",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "success": ok > 0,
            "message": f"{ok} of {len(results)} new telematics file(s) read",
        })
    return {"success": True, "new_files": len(results), "loaded": ok, "results": results}


async def scheduled_telematics_ingest():
    try:
        out = await _run_telematics_ingest()
        if out.get("new_files"):
            logger.info(f"Telematics: {out['loaded']} of {out['new_files']} file(s) loaded")
    except Exception as e:
        logger.error(f"Telematics ingest error: {e}")


async def _link_telematics_machines(relink: bool = False):
    """Tie each telematics serial to an asset. Done once per machine and
    stored against the SERIAL, so it survives every future name change —
    which is why AssetList needs no serial column."""
    q = {} if relink else {"confirmed": {"$ne": True}}
    known = {d["serial"]: d async for d in db.machine_links.find({}, {"_id": 0})}

    serials = await db.machine_days.distinct("serial")
    todo = [s for s in serials if relink or s not in known
            or known[s].get("confidence") in ("none", "ambiguous")]
    if not todo:
        return {"linked": 0, "checked": 0}

    assets = await db.assets.find(ACTIVE_ASSETS, {"_id": 0, "name": 1, "make": 1}).to_list(length=5000)
    index = tele.build_asset_index(assets)
    now = datetime.now(timezone.utc).isoformat()

    linked = 0
    for serial in todo:
        if known.get(serial, {}).get("confirmed"):
            continue  # a human has set this one; leave it alone
        row = await db.machine_days.find_one({"serial": serial}, {"_id": 0, "nickname": 1},
                                             sort=[("date", -1)])
        nickname = (row or {}).get("nickname", "")
        m = tele.match_machine(nickname, index)
        await db.machine_links.update_one(
            {"serial": serial},
            {"$set": {"serial": serial, "nickname": nickname, **m, "updated_at": now}},
            upsert=True,
        )
        if m.get("asset_name"):
            linked += 1
    return {"linked": linked, "checked": len(todo)}


@app.get("/api/admin/telematics/links")
async def telematics_links():
    """Which telematics machine is which asset — and which couldn't be worked
    out. Anything listed under `needs_attention` wants a human decision."""
    links = await db.machine_links.find({}, {"_id": 0}).to_list(length=1000)
    links.sort(key=lambda l: (l.get("confidence") != "none", l.get("nickname") or ""))
    good = [l for l in links if l.get("asset_name")]
    bad = [l for l in links if not l.get("asset_name")]
    return {
        "total": len(links),
        "matched": len(good),
        "needs_attention": bad,
        "links": good,
    }


class MachineLink(BaseModel):
    serial: str
    asset_make: str
    asset_name: str


@app.post("/api/admin/telematics/link")
async def telematics_set_link(payload: MachineLink):
    """Set a link by hand. Marked confirmed, so the matcher never overrides it."""
    now = datetime.now(timezone.utc).isoformat()
    await db.machine_links.update_one(
        {"serial": payload.serial},
        {"$set": {"serial": payload.serial, "asset_make": payload.asset_make,
                  "asset_name": payload.asset_name, "matched_by": "set by hand",
                  "confidence": "high", "confirmed": True, "updated_at": now}},
        upsert=True,
    )
    return {"success": True, "serial": payload.serial, "asset_name": payload.asset_name}


@app.post("/api/admin/telematics/relink")
async def telematics_relink():
    """Re-run the matcher over every machine (leaves hand-set links alone)."""
    return await _link_telematics_machines(relink=True)


@app.post("/api/admin/telematics/process-now")
@app.get("/api/admin/telematics/process-now")
async def telematics_process_now(force: bool = False):
    """Read the inbox on demand rather than waiting for the hour.

    Answers a GET as well as a POST on purpose. Typing the address into a
    browser sends a GET, and POST-only meant it came back Method Not Allowed
    and quietly did nothing — which looked exactly like the ingest being
    broken. It only reads a folder and stores what it finds, so there is no
    harm in it being reachable from the address bar."""
    return await _run_telematics_ingest(force=force)


@app.get("/api/admin/telematics/inbox")
async def telematics_inbox():
    """What the app can actually see in the Telematics Inbox, and what it has
    made of each file. First stop when something looks wrong."""
    try:
        drive_id, items = await asyncio.to_thread(
            sharepoint_auto_sync.list_folder, tele.TELEMATICS_FOLDER)
    except Exception as e:
        return {"folder": tele.TELEMATICS_FOLDER, "reachable": False, "error": str(e)[:300]}
    seen = {d["name"]: d async for d in db.telematics_files.find({}, {"_id": 0})}
    return {
        "folder": tele.TELEMATICS_FOLDER,
        "reachable": True,
        "files": [{
            "name": i["name"], "size": i["size"], "modified": i["modified"],
            "status": seen.get(i["name"], {}).get("status", "not read yet"),
            "message": seen.get(i["name"], {}).get("message"),
            "date": seen.get(i["name"], {}).get("date"),
        } for i in items],
        "machine_days_stored": await db.machine_days.count_documents({}),
    }


@app.get("/api/admin/telematics/missing")
async def telematics_missing(days: int = 14):
    """Which of the last N days we have no machine data for.

    The feed stopped for two days at the start of October and nothing said
    so — it was spotted a week later, by which time the John Deere download
    links had expired and the data was gone for good. Those links last seven
    days, so a gap is only recoverable if it is noticed quickly. This makes
    that possible."""
    days = max(1, min(days, 120))
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/London")).date()
    # yesterday is the newest day that CAN exist: the email arrives the
    # morning after the work
    wanted = [(today - timedelta(days=i + 1)).isoformat() for i in range(days)]

    held = set(await db.machine_days.distinct(
        "date", {"date": {"$gte": wanted[-1], "$lte": wanted[0]}}))
    missing = [d for d in wanted if d not in held]

    def recoverable(d):
        """A gap is only worth chasing while the download link still works."""
        return (today - parse_iso_date(d)).days <= 7

    counts = {}
    for d in sorted(held):
        counts[d] = await db.machine_days.count_documents({"date": d})

    return {
        "checked": f"{wanted[-1]} to {wanted[0]}",
        "days_looked_at": days,
        "held": len(held),
        "missing": missing,
        "missing_count": len(missing),
        "still_recoverable": [d for d in missing if recoverable(d)],
        "gone_for_good": [d for d in missing if not recoverable(d)],
        "machines_per_day": counts,
        "healthy": not missing,
        "message": (
            "Every day accounted for." if not missing else
            f"{len(missing)} day(s) with no telematics. "
            + (f"{len([d for d in missing if recoverable(d)])} can still be "
               "rescued — the John Deere links last 7 days. "
               if any(recoverable(d) for d in missing) else "")
            + "Check Power Automate's run history and your inbox."),
    }


@app.get("/api/telematics/daily")
async def telematics_daily(date: str = None):
    """Hours and fuel per machine for one day. Defaults to the most recent
    day we hold, which is normally yesterday."""
    if not date:
        latest = await db.machine_days.find_one({}, {"_id": 0, "date": 1}, sort=[("date", -1)])
        if not latest:
            return {"date": None, "machines": [], "totals": {}}
        date = latest["date"]
    rows = await db.machine_days.find({"date": date}, {"_id": 0}).to_list(length=1000)
    links = {l["serial"]: l async for l in db.machine_links.find({}, {"_id": 0})}
    for r in rows:
        link = links.get(r.get("serial")) or {}
        r["asset_make"] = link.get("asset_make")
        r["asset_name"] = link.get("asset_name")
        r["matched_by"] = link.get("matched_by")
    rows.sort(key=lambda r: -(r.get("total_l") or 0))
    th = sum(r.get("total_h") or 0 for r in rows)
    tl = sum(r.get("total_l") or 0 for r in rows)
    ti = sum(r.get("idle_h") or 0 for r in rows)
    return {
        "date": date,
        "machines": rows,
        "totals": {
            "machines": len(rows),
            "hours": round(th, 2),
            "litres": round(tl, 1),
            "l_per_h": round(tl / th, 2) if th else None,
            "idle_pct": round(ti / th * 100) if th else None,
        },
    }


@app.get("/api/telematics/machine/{serial}")
async def telematics_machine(serial: str, days: int = 30):
    """One machine's recent days, newest first."""
    days = max(1, min(days, 365))
    rows = await db.machine_days.find({"serial": serial}, {"_id": 0}) \
        .sort("date", -1).to_list(length=days)
    return {"serial": serial, "days": rows}


# ---- Go2Clock payroll hours (weekly CSV, dropped in by an admin) -----------
#
# Go2Clock and the Name List do NOT agree about employee numbers: on the
# 21-27 Sep file twelve people who had worked all week were in Go2Clock under
# a newer clock number than the app holds. Joining on number alone would have
# thrown away 988 hours in a single week, so every person is matched on number
# first and name second, and anything that still can't be placed is listed on
# screen rather than dropped quietly.


def _ts_key(p):
    """A stable id for a Go2Clock person. Payroll number where there is one,
    otherwise the clock id (contractors are on the clock with no payroll
    number at all)."""
    return (p.get("payroll_no") or "").strip() or f"C{(p.get('clock_id') or '').strip()}"


async def _ts_staff_index():
    staff = await db.staff.find(
        {}, {"_id": 0, "employee_number": 1, "name": 1}).to_list(length=5000)
    return g2c.build_staff_index(staff)


@app.post("/api/timesheets/upload")
async def upload_timesheet(file: UploadFile = File(...), _: bool = Depends(require_admin)):
    """Read a Go2Clock weekly timesheet export and store the hours."""
    raw = await file.read()
    return await _ingest_timesheet_bytes(raw, file.filename or "")


async def _ingest_timesheet_bytes(raw: bytes, filename: str = "") -> dict:
    """A Go2Clock weekly timesheet import, from bytes. Shared by the drop zone
    and the Payroll Inbox. Re-reading the same week overwrites it."""
    if not raw:
        raise HTTPException(status_code=400, detail="That file came through empty.")

    try:
        people, week_start, week_end = await asyncio.to_thread(g2c.parse_timesheet, raw)
    except Exception as e:
        logger.exception("timesheet parse failed")
        raise HTTPException(status_code=400, detail=f"Couldn't read that file: {e}")

    if not people or not week_start:
        raise HTTPException(
            status_code=400,
            detail="No employee blocks found — is that the Go2Clock timesheet "
                   "export rather than another report?")

    index = await _ts_staff_index()
    confirmed = {d["key"]: d async for d in db.timesheet_links.find({}, {"_id": 0})}

    now = datetime.now(timezone.utc).isoformat()
    day_ops, week_ops, link_ops = [], [], []
    unmatched, renumbered = [], []
    worked = 0
    total_hours = 0.0

    for p in people:
        key = _ts_key(p)
        if not key:
            continue
        name = p.get("name") or ""

        link = confirmed.get(key)
        if link and link.get("confirmed"):
            m = {"employee_number": link.get("employee_number"),
                 "staff_name": link.get("staff_name"),
                 "matched_by": "set by hand", "confidence": "high"}
        else:
            m = g2c.match_person(p.get("payroll_no"), name, index)
            link_ops.append(UpdateOne(
                {"key": key},
                {"$set": {"key": key, "g2c_name": name,
                          "payroll_no": p.get("payroll_no"),
                          "clock_id": p.get("clock_id"),
                          "dept": p.get("dept"),
                          "employee_number": m.get("employee_number"),
                          "staff_name": m.get("staff_name"),
                          "matched_by": m.get("matched_by"),
                          "confidence": m.get("confidence"),
                          "note": m.get("note"),
                          "updated_at": now}},
                upsert=True))

        hours = p.get("total_hours") or 0.0
        total_hours += hours
        if hours > 0:
            worked += 1
            if not m.get("employee_number"):
                unmatched.append({"key": key, "name": name, "dept": p.get("dept"),
                                  "hours": round(hours, 2), "note": m.get("note")})
            elif m.get("matched_by") == "name":
                renumbered.append({"name": name, "go2clock": p.get("payroll_no"),
                                   "app": m.get("employee_number"),
                                   "hours": round(hours, 2)})

        common = {
            "key": key, "g2c_name": name, "payroll_no": p.get("payroll_no"),
            "clock_id": p.get("clock_id"), "dept": p.get("dept"),
            "employee_number": m.get("employee_number"),
            "staff_name": m.get("staff_name"),
            "matched_by": m.get("matched_by"),
        }

        for d in p.get("days", []):
            if not d.get("date"):
                continue
            day_ops.append(UpdateOne(
                {"key": key, "date": d["date"]},
                {"$set": {**common, "date": d["date"], "dow": d.get("dow"),
                          "hours": d.get("hours") or 0.0,
                          "pairs": d.get("pairs", []),
                          "tardy": d.get("tardy"),
                          "week_start": week_start,
                          "updated_at": now}},
                upsert=True))

        week_ops.append(UpdateOne(
            {"key": key, "week_start": week_start},
            {"$set": {**common, "week_start": week_start, "week_end": week_end,
                      "total_hours": round(hours, 2),
                      "contract_hours": p.get("contract_hours"),
                      "overtime": p.get("overtime", {}),
                      "absence": p.get("absence", {}),
                      "approved": bool(p.get("approved")),
                      "updated_at": now}},
            upsert=True))

    if day_ops:
        await db.timesheet_days.bulk_write(day_ops, ordered=False)
    if week_ops:
        await db.timesheet_weeks.bulk_write(week_ops, ordered=False)
    if link_ops:
        await db.timesheet_links.bulk_write(link_ops, ordered=False)

    await db.sync_logs.insert_one({
        "type": "timesheet_upload",
        "timestamp": now,
        "success": True,
        "message": f"{worked} people, {round(total_hours, 2)} hours, "
                   f"week of {week_start}",
    })

    unmatched.sort(key=lambda u: -u["hours"])
    return {
        "success": True,
        "week_start": week_start,
        "week_end": week_end,
        "people": len(people),
        "worked": worked,
        "total_hours": round(total_hours, 2),
        "unmatched_hours": round(sum(u["hours"] for u in unmatched), 2),
        "unmatched": unmatched,
        "renumbered": sorted(renumbered, key=lambda r: -r["hours"]),
    }


@app.get("/api/timesheets/weeks")
async def timesheet_weeks(_: bool = Depends(require_admin)):
    """Which weeks have been uploaded, newest first."""
    weeks = await db.timesheet_weeks.distinct("week_start")
    return {"weeks": sorted([w for w in weeks if w], reverse=True)}


@app.get("/api/timesheets/week")
async def timesheet_week(week_start: str = None, _: bool = Depends(require_admin)):
    """Everyone's hours for one week. Defaults to the latest week held."""
    if not week_start:
        latest = await db.timesheet_weeks.find_one(
            {}, {"_id": 0, "week_start": 1}, sort=[("week_start", -1)])
        if not latest:
            return {"week_start": None, "people": [], "totals": {}}
        week_start = latest["week_start"]

    rows = await db.timesheet_weeks.find(
        {"week_start": week_start}, {"_id": 0}).to_list(length=2000)
    days = await db.timesheet_days.find(
        {"week_start": week_start}, {"_id": 0}).to_list(length=20000)

    by_key = {}
    for d in days:
        by_key.setdefault(d["key"], []).append(
            {"date": d["date"], "dow": d.get("dow"), "hours": d.get("hours") or 0.0})
    for r in rows:
        r["days"] = sorted(by_key.get(r["key"], []), key=lambda d: d["date"])

    rows = [r for r in rows if (r.get("total_hours") or 0) > 0]
    rows.sort(key=lambda r: -(r.get("total_hours") or 0))
    total = sum(r.get("total_hours") or 0 for r in rows)
    return {
        "week_start": week_start,
        "week_end": rows[0].get("week_end") if rows else None,
        "people": rows,
        "totals": {
            "people": len(rows),
            "hours": round(total, 2),
            "matched": sum(1 for r in rows if r.get("employee_number")),
            "approved": sum(1 for r in rows if r.get("approved")),
        },
    }


@app.get("/api/timesheets/person/{employee_number}")
async def timesheet_person(employee_number: str, weeks: int = 8, _: bool = Depends(require_admin)):
    """One person's recent weeks and days — the payroll side of their costings."""
    weeks = max(1, min(weeks, 52))
    wk = await db.timesheet_weeks.find(
        {"employee_number": employee_number}, {"_id": 0}) \
        .sort("week_start", -1).to_list(length=weeks)
    starts = [w["week_start"] for w in wk]
    days = await db.timesheet_days.find(
        {"employee_number": employee_number, "week_start": {"$in": starts}},
        {"_id": 0}).sort("date", -1).to_list(length=weeks * 7 + 10)
    return {"employee_number": employee_number, "weeks": wk, "days": days}


@app.get("/api/admin/timesheets/unmatched")
async def timesheet_unmatched(_: bool = Depends(require_admin)):
    """Who the app couldn't place, and who it placed by name because their
    number has changed. Both want tidying up on the Name List eventually."""
    links = await db.timesheet_links.find({}, {"_id": 0}).to_list(length=5000)
    hours = {}
    async for w in db.timesheet_weeks.find({}, {"_id": 0, "key": 1, "total_hours": 1}):
        hours[w["key"]] = hours.get(w["key"], 0) + (w.get("total_hours") or 0)
    for l in links:
        l["hours_held"] = round(hours.get(l["key"], 0), 2)
    missing = [l for l in links if not l.get("employee_number")]
    by_name = [l for l in links if l.get("matched_by") == "name"]
    missing.sort(key=lambda l: -l["hours_held"])
    by_name.sort(key=lambda l: -l["hours_held"])
    return {"total": len(links), "not_matched": missing, "matched_by_name": by_name}


class TimesheetLink(BaseModel):
    key: str
    employee_number: str


@app.post("/api/admin/timesheets/link")
async def timesheet_set_link(payload: TimesheetLink, _: bool = Depends(require_admin)):
    """Tie a Go2Clock person to a member of staff by hand. Marked confirmed,
    so a later upload never overrides it."""
    staff = await db.staff.find_one(
        {"employee_number": payload.employee_number}, {"_id": 0, "name": 1})
    if not staff:
        raise HTTPException(status_code=404,
                            detail=f"No one on the Name List with number {payload.employee_number}")
    now = datetime.now(timezone.utc).isoformat()
    await db.timesheet_links.update_one(
        {"key": payload.key},
        {"$set": {"key": payload.key, "employee_number": payload.employee_number,
                  "staff_name": staff.get("name"), "matched_by": "set by hand",
                  "confidence": "high", "confirmed": True, "note": None,
                  "updated_at": now}},
        upsert=True)
    await db.timesheet_days.update_many(
        {"key": payload.key},
        {"$set": {"employee_number": payload.employee_number,
                  "staff_name": staff.get("name"), "matched_by": "set by hand"}})
    await db.timesheet_weeks.update_many(
        {"key": payload.key},
        {"$set": {"employee_number": payload.employee_number,
                  "staff_name": staff.get("name"), "matched_by": "set by hand"}})
    return {"success": True, "key": payload.key, "staff_name": staff.get("name")}



# ---- Where everything comes from ------------------------------------------
#
# Twelve feeds now run into and out of this app on four different schedules,
# and nobody can hold that in their head. This builds the picture from the
# live database rather than from a diagram someone drew once: every link, its
# source, where it lands, how often, when it last ran and whether that is
# recent enough to be healthy.


async def _last_log(kind):
    return await db.sync_logs.find_one(
        {"type": kind}, {"_id": 0}, sort=[("timestamp", -1)])


@app.get("/api/admin/data-map")
async def data_map(_: bool = Depends(require_admin)):
    now = datetime.now(timezone.utc)

    def ago(ts):
        if not ts:
            return None, None
        try:
            t = ts if isinstance(ts, datetime) else datetime.fromisoformat(
                str(ts).replace("Z", "+00:00"))
            if not t.tzinfo:
                t = t.replace(tzinfo=timezone.utc)
            hrs = (now - t).total_seconds() / 3600
            return t.isoformat(), round(hrs, 1)
        except Exception:
            return str(ts), None

    sched = await _last_log("scheduled")
    wp = await _last_log("scheduled_workplan")
    tel = await _last_log("scheduled_telematics")
    ts_log = await _last_log("timesheet_upload")
    pay_log = await _last_log("payroll_upload")
    inbox_log = await _last_log("scheduled_payroll_inbox")
    jl = await db.job_lists.find_one({"key": "current"}, {"_id": 0}) or {}
    bk_last = await db.backup_runs.find_one(
        {"saved_to_sharepoint": True}, {"_id": 0}, sort=[("taken_at", -1)])
    tract = await db.tractor_utilisation.find_one({}, {"_id": 0, "uploaded_at": 1})
    plan = await db.workplan.find_one({}, {"_id": 0, "updated_at": 1, "week_start": 1})
    period = await db.payroll_periods.find_one({}, {"_id": 0}, sort=[("period_start", -1)])
    week = await db.timesheet_weeks.find_one({}, {"_id": 0}, sort=[("week_start", -1)])

    fieldplan_at = None
    try:
        fieldplan_at = datetime.fromtimestamp(
            os.path.getmtime(FIELDPLAN_PATH), timezone.utc).isoformat()
    except Exception:
        pass

    async def count(name):
        try:
            return await db[name].count_documents({})
        except Exception:
            return None

    def link(**kw):
        at, hrs = ago(kw.pop("at", None))
        due = kw.pop("stale_after_hours", None)
        kw["last"] = at
        kw["hours_ago"] = hrs
        if hrs is None:
            kw["health"] = "never run"
        elif due and hrs > due:
            kw["health"] = "overdue"
        else:
            kw["health"] = "ok"
        return kw

    incoming = [
        link(name="Staff / Name List", source="SharePoint · Name List.xlsx",
             into="staff", how="Microsoft Graph, app-only",
             when="every hour at :05", at=(sched or {}).get("timestamp"),
             stale_after_hours=3, holds=await count("staff"),
             note="Employee numbers come from here. They are the join to Go2Clock and payroll."),
        link(name="Jobs & Crop/Departments", source="SharePoint · Name List.xlsx → Departments tab",
             into="job_lists", how="read with the staff sync, columns found by heading",
             when="every hour at :05, and on startup", at=jl.get("updated_at"),
             stale_after_hours=24,
             holds=f"{len(jl.get('jobs', []))} jobs, {len(jl.get('departments', []))} departments",
             note="Add a row to the Departments tab and it reaches every dropdown within the hour."),
        link(name="Assets", source="SharePoint · AssetList.xlsx",
             into="assets", how="Microsoft Graph, app-only",
             when="every hour at :05", at=(sched or {}).get("timestamp"),
             stale_after_hours=3, holds=await count("assets"),
             note="Renamed machines are marked retired, never deleted — the feeds leave retired ones out."),
        link(name="Field plan & map", source="GitHub · Abrey-Cropping",
             into="a file on the server", how="downloaded as HTML",
             when="every hour at :15", at=fieldplan_at, stale_after_hours=3,
             holds="675 fields", note="Where the field list and this year's crop come from."),
        link(name="Daily Work Plan", source="SharePoint · DailyWorkPlanApp.xlsx",
             into="workplan", how="Microsoft Graph, columns found by heading",
             when="every hour at :35", at=(wp or {}).get("timestamp"),
             stale_after_hours=3, holds=(plan or {}).get("week_start"),
             note="STILL READS THE OLD LAYOUT. The new seven-column workbook needs the parser updating first."),
        link(name="John Deere telematics", source="SharePoint · Telematics Inbox (Power Automate drops the email there)",
             into="machine_days", how="pulls the CSV link out of the email and downloads it",
             when="every hour at :45", at=(tel or {}).get("timestamp"),
             stale_after_hours=26, holds=await count("machine_days"),
             note="Download links expire after 7 days — a missed week is gone for good."),
        link(name="Pay run & clock hours (email)",
             source="SharePoint · Payroll Inbox (Power Automate drops the attachment there)",
             into="payroll_people / payroll_periods / timesheet_days",
             how="reads a .xlsx as a pay run and a .csv as a Go2Clock week",
             when="every hour at :50", at=(inbox_log or {}).get("timestamp"),
             stale_after_hours=24 * 35, holds=await count("payroll_files"),
             note="Same code as the Admin drop zones, so an emailed file lands in the same place."),
        link(name="Stock Control", source="Railway · stock.abreys.app",
             into="read live, not stored", how="/api/stock/summary",
             when="when the dashboard asks", at=None,
             holds="Stores and Graders tabs", note="Moved off Emergent in v7.7. STOCK_API_BASE in Railway overrides the address."),
    ]

    uploads = [
        link(name="Tractor utilisation (weekly)", source="John Deere Machine Analyzer .xlsx",
             into="tractor_utilisation", how="dragged onto the Admin page",
             when="whenever you do it", at=(tract or {}).get("uploaded_at"),
             holds="one report at a time",
             note="Separate from the daily telematics above. The Tractors tab prefers the daily one."),
        link(name="Payroll hours", source="Go2Clock weekly timesheet .csv",
             into="timesheet_days / timesheet_weeks", how="dragged onto the Admin page",
             when="weekly, Monday for the week just gone", at=(ts_log or {}).get("timestamp"),
             holds=(week or {}).get("week_start"),
             note="Matched on payroll number, then name. Also arrives by itself through the Payroll Inbox above."),
        link(name="Payroll cost", source="Standard Payroll Summary Report .xlsx",
             into="payroll_people / payroll_periods", how="dragged onto the Admin page",
             when="each pay run, four-weekly", at=(pay_log or {}).get("timestamp"),
             holds=(period or {}).get("period_start"),
             note="Gross + employer NICs + employer net pension, divided by the hours for the same dates."),
    ]

    outgoing = [
        link(name="Dropdown feeds", source="this app",
             into="the Excel work plan, via Power Query",
             how="/api/lists/{names,fields,jobs,departments,machines,implements}.csv",
             when="when the workbook is opened", at=None,
             holds="needs LISTS_KEY", note="Open the workbook and every dropdown catches up."),
        link(name="Nightly backup", source="the whole database",
             into="SharePoint · Apps/Checklist App/Backups",
             how="zipped, one JSON file per collection",
             when="every night at 01:20", at=(bk_last or {}).get("taken_at"),
             stale_after_hours=48, holds=(bk_last or {}).get("file"),
             note="Photos are left out on purpose — they would make it enormous."),
    ]

    all_links = incoming + uploads + outgoing
    return {
        "checked_at": now.isoformat(),
        "incoming": incoming,
        "uploads": uploads,
        "outgoing": outgoing,
        "problems": [l["name"] for l in all_links if l["health"] in ("overdue", "never run")],
        "schedule": "staff, jobs and assets :05 · field plan :15 · work plan :35 · "
                    "telematics :45 · backup 01:20 (UK time)",
    }


# ---- Nightly backup --------------------------------------------------------


APP_VERSION = "7.4"


async def _run_backup(include_photos: bool = False, to_sharepoint: bool = True):
    """Build the zip and, if asked, push it into SharePoint."""
    started = datetime.now(timezone.utc)
    data, manifest = await bk.build_zip(db, include_photos, APP_VERSION)
    name = bk.filename(started, include_photos)
    result = {"file": name, "bytes": len(data), "manifest": manifest,
              "saved_to_sharepoint": False, "error": None}

    if to_sharepoint:
        try:
            await asyncio.to_thread(
                sharepoint_auto_sync.upload_file, bk.BACKUP_FOLDER, name, data)
            result["saved_to_sharepoint"] = True
        except Exception as e:
            result["error"] = str(e)[:400]
            logger.error("backup upload failed: %s", e)

    await db.backup_runs.insert_one({
        "taken_at": started.isoformat(),
        "file": name,
        "bytes": len(data),
        "documents": manifest.get("total_documents"),
        "include_photos": include_photos,
        "saved_to_sharepoint": result["saved_to_sharepoint"],
        "error": result["error"],
        "notes": manifest.get("notes", []),
    })
    # keep the log tidy — 400 runs is over a year of nightlies
    old = await db.backup_runs.count_documents({})
    if old > 400:
        cut = await db.backup_runs.find({}, {"_id": 1}).sort("taken_at", 1) \
            .to_list(length=old - 400)
        if cut:
            await db.backup_runs.delete_many({"_id": {"$in": [c["_id"] for c in cut]}})
    return result


async def scheduled_backup():
    try:
        out = await _run_backup(include_photos=False, to_sharepoint=True)
        if out["saved_to_sharepoint"]:
            logger.info("Backup saved: %s (%s bytes)", out["file"], out["bytes"])
        else:
            logger.error("Backup BUILT but NOT SAVED: %s", out["error"])
    except Exception as e:
        logger.error("scheduled backup failed: %s", e)
        await db.backup_runs.insert_one({
            "taken_at": datetime.now(timezone.utc).isoformat(),
            "file": None, "bytes": 0, "saved_to_sharepoint": False,
            "error": f"failed before it started: {str(e)[:300]}",
        })


@app.get("/api/admin/backup")
async def download_backup(photos: bool = False, _: bool = Depends(require_admin)):
    """Download a backup right now. `?photos=true` includes the photo data,
    which makes it very much bigger."""
    data, manifest = await bk.build_zip(db, photos, APP_VERSION)
    name = bk.filename(include_photos=photos)
    await db.backup_runs.insert_one({
        "taken_at": datetime.now(timezone.utc).isoformat(),
        "file": name, "bytes": len(data),
        "documents": manifest.get("total_documents"),
        "include_photos": photos, "saved_to_sharepoint": False,
        "error": None, "notes": ["downloaded by hand"],
    })
    return StreamingResponse(
        io.BytesIO(data), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/admin/backup/run-now")
async def backup_run_now(photos: bool = False, _: bool = Depends(require_admin)):
    """Do tonight's backup now, into SharePoint. Good for proving it works."""
    return await _run_backup(include_photos=photos, to_sharepoint=True)


@app.get("/api/admin/backup/status")
async def backup_status(_: bool = Depends(require_admin)):
    """Has it actually been running? First thing to check."""
    runs = await db.backup_runs.find({}, {"_id": 0}) \
        .sort("taken_at", -1).to_list(length=30)
    saved = [r for r in runs if r.get("saved_to_sharepoint")]
    counts = {}
    for name in bk.COLLECTIONS:
        try:
            counts[name] = await db[name].count_documents({})
        except Exception:
            counts[name] = None
    return {
        "folder": bk.BACKUP_FOLDER,
        "last_run": runs[0] if runs else None,
        "last_saved_to_sharepoint": saved[0] if saved else None,
        "healthy": bool(saved) and saved[0]["taken_at"] > (
            datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
        "recent": runs,
        "documents_now": counts,
        "total_documents_now": sum(v or 0 for v in counts.values()),
    }


# ---- List feeds for the Excel work plan ------------------------------------
#
# The Daily Work Plan's dropdowns have to stay in step with the Name List, the
# AssetList and the FieldPlan without anyone copying and pasting. The app
# already syncs all three from SharePoint every hour, so it serves them here
# as plain CSV and Excel pulls them in with Power Query.
#
# These are NOT open. Employee numbers are the login, so the feed needs a key:
# set LISTS_KEY in Railway and put it on the end of the URL.

LISTS_KEY = os.environ.get("LISTS_KEY", "")

# which departments are a crop in their own right — the rest are places or
# activities (Estate Maintance, Onion Grader) with no crop of their own
DEPT_CROPS = {
    "Potatoes": ["Potatoes", "Seed Potatoes"],
    "Salad Potatoes": ["Salad Potatoes"],
    "Onions": ["Onions"],
    "Wheat": ["Wheat"],
    "AD Maize": ["Maize"],
    "AD Rye": ["Rye"],
    "Rye": ["Rye"],
    "Beans": ["Beans"],
    "Sugar Beet": ["Sugarbeet"],
    "Carrots": ["Carrots"],
    "Parsnips": ["Parsnips"],
}

MACHINE_TYPES = {"tractor", "forklift", "forklifts", "forklift - s", "harvester",
                 "cars/vans", "car/van", "hgv", "mewp", "loadall", "telehandler"}
IMPLEMENT_TYPES = {"trailed implement", "mounted implement", "hire trailer",
                   "trailed", "mounted"}


def _csv_response(rows, filename):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for r in rows:
        w.writerow(r)
    return StreamingResponse(
        io.BytesIO(buf.getvalue().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def _fieldplan_rows():
    """Every field with its estate, hectares and this year's crop, read out of
    the synced FieldPlan page."""
    try:
        html = await asyncio.to_thread(
            lambda: open(FIELDPLAN_PATH, encoding="utf-8", errors="ignore").read())
    except Exception:
        return []
    i = html.find("const F=[")
    if i == -1:
        return []
    import json as _json
    try:
        data = _json.loads(html[i + len("const F="):html.find("];", i) + 1])
    except Exception:
        return []
    year = str(datetime.now(timezone.utc).year)
    rows = []
    for f in data:
        estate = (f.get("estate") or "").strip()
        name = (f.get("field") or "").strip()
        if not name:
            continue
        crop = (f.get("history") or {}).get(year) or (f.get("plan") or {}).get(year) or ""
        rows.append([f"{estate} — {name}" if estate else name,
                     estate, name, f.get("ha") or "", crop])
    rows.sort(key=lambda r: r[0])
    return rows


@app.get("/api/lists/{which}.csv")
async def list_feed(which: str, key: str = ""):
    """One list as CSV, for the work plan's dropdowns to refresh from."""
    if not LISTS_KEY:
        raise HTTPException(
            status_code=503,
            detail="LISTS_KEY is not set on the server, so these feeds are switched off.")
    if key != LISTS_KEY:
        raise HTTPException(status_code=403, detail="Wrong or missing key.")

    which = (which or "").lower()

    if which == "names":
        staff = await db.staff.find(
            {}, {"_id": 0, "employee_number": 1, "name": 1}).to_list(length=5000)
        rows = [["Name", "Employee No", "App key"]]
        seen = set()
        for s in staff:
            num = str(s.get("employee_number") or "").strip()
            key_nm = (s.get("name") or "").strip()
            if not num or not key_nm or num in seen:
                continue
            seen.add(num)
            # bd.pretty_name rather than a plain lower-to-upper split: that
            # split turns ConorMcShane into "Conor Mc Shane" and
            # Adelin-GabrielIovu into "Adelin- Gabriel Iovu", and the second
            # one broke the work plan's Employee No lookup for four people.
            rows.append([bd.pretty_name(key_nm), num, key_nm])
        rows[1:] = sorted(rows[1:], key=lambda r: r[0].lower())
        return _csv_response(rows, "names.csv")

    if which in ("jobs", "departments"):
        doc = await db.job_lists.find_one({"key": "current"}, {"_id": 0}) or {}
        if not (doc.get("jobs") or doc.get("departments")):
            # Never hand back an empty list just because the app restarted —
            # but never hang on it either. Healing this means downloading the
            # Name List from SharePoint and parsing it, which can take tens of
            # seconds; done inline with no limit, Excel gives up first and
            # reports "Download did not complete" with nothing to show for it.
            # So: wait a few seconds, then serve whatever we have and let the
            # refresh finish in the background.
            try:
                await asyncio.wait_for(_save_job_lists(), timeout=8)
            except asyncio.TimeoutError:
                logger.warning("job list refresh still running — serving what we have")
            except Exception as e:
                logger.warning("job list refresh failed: %s", e)
            doc = await db.job_lists.find_one({"key": "current"}, {"_id": 0}) or {}
        vals = doc.get("jobs" if which == "jobs" else "departments", [])

        # A SECOND COLUMN, on purpose. These two lists are one column of
        # words, so the file contained no commas at all — and Excel's Get
        # Data, finding no comma to split on, guessed SPACE instead. That
        # tore "Salad Potatoes" into two cells and turned the heading
        # "Crop / Department" into three columns. A real comma on every line
        # leaves nothing to guess at.
        if which == "jobs":
            return _csv_response(
                [["Job", "Notes"]] + [[v, ""] for v in vals], "jobs.csv")

        crops = {c for cl in DEPT_CROPS.values() for c in cl}
        rows = [[v, "Crop" if v in DEPT_CROPS else "Department"] for v in vals]
        return _csv_response([["Department", "Kind"]] + rows, "departments.csv")

    if which in ("machines", "implements"):
        # Renaming a machine on the AssetList does NOT remove the old record:
        # the sync upserts on make+name and marks whatever vanished as
        # `retired` instead of deleting it. So "AFM 26" existed twice — once
        # under its old name and once under the new one — and the dropdown
        # offered both. Retired assets are left out here.
        assets = await db.assets.find(
            {"retired": {"$ne": True}},
            {"_id": 0, "make": 1, "name": 1, "check_type": 1}).to_list(length=5000)
        want = MACHINE_TYPES if which == "machines" else IMPLEMENT_TYPES
        picked = [(( a.get("make") or "").strip(), (a.get("name") or "").strip())
                  for a in assets
                  if (a.get("check_type") or "").strip().lower() in want]
        picked = sorted({p for p in picked if p[1]})

        # The dropdown shows the AssetList name EXACTLY as it is written there,
        # so the two always read the same. The make is only bolted on the front
        # when a bare name would otherwise be ambiguous — which means the asset
        # list has two of them, and that is worth knowing about.
        counts = {}
        for _, nm in picked:
            counts[nm] = counts.get(nm, 0) + 1
        rows = []
        for make, nm in picked:
            label = nm if counts[nm] == 1 else (f"{make} {nm}".strip() if make else nm)
            rows.append([label, make, nm])
        rows.sort(key=lambda r: r[0].lower())

        head = "Machine" if which == "machines" else "Implement"
        extra = ([["No machine", "", ""], ["Own machine (contractor)", "", ""],
                  ["Hire tractor", "", ""]]
                 if which == "machines" else [["Nothing on the back", "", ""]])
        return _csv_response([[head, "Make", "AssetList name"]] + extra + rows,
                             f"{which}.csv")

    if which == "fields":
        rows = await _fieldplan_rows()
        return _csv_response(
            [["Field", "Estate", "Name", "Hectares", "Crop"]] + rows, "fields.csv")

    raise HTTPException(
        status_code=404,
        detail="Unknown list. Try names, jobs, departments, machines, implements or fields.")


@app.get("/api/lists")
async def list_feeds_index(key: str = ""):
    """What each feed currently holds — a quick way to check they're alive."""
    if not LISTS_KEY or key != LISTS_KEY:
        raise HTTPException(status_code=403, detail="Wrong or missing key.")
    doc = await db.job_lists.find_one({"key": "current"}, {"_id": 0}) or {}
    assets = await db.assets.find({"retired": {"$ne": True}},
                                  {"_id": 0, "check_type": 1}).to_list(length=5000)
    types = [(a.get("check_type") or "").strip().lower() for a in assets]
    return {
        "names": await db.staff.count_documents({}),
        "jobs": len(doc.get("jobs", [])),
        "departments": len(doc.get("departments", [])),
        "machines": sum(1 for t in types if t in MACHINE_TYPES),
        "implements": sum(1 for t in types if t in IMPLEMENT_TYPES),
        "fields": len(await _fieldplan_rows()),
        "asset_check_types": sorted(set(types)),
        "retired_assets_hidden": await db.assets.count_documents({"retired": True}),
    }


# ---- Payroll cost (Standard Payroll Summary Report, 4-weekly) -------------
#
# Go2Clock says how long someone worked. This says what it cost. Divide one
# by the other over the SAME period and you have a real £ per hour per
# person, which is the only honest way to put money against a job record.
#
#     cost = Total Gross Pay + Employer NICs + Employer Net Pension
#
# The hours MUST come from the same dates as the payroll run. Dividing a
# four-week cost by one week's hours produces nonsense — it made one man
# look like £63 an hour because he happened to be off that week. So the
# rates endpoint reports which weeks are missing rather than guessing.


async def _payroll_indexes():
    """Lookups for matching a payroll row: everyone on the clock, and
    everyone on the Name List."""
    links = await db.timesheet_links.find({}, {"_id": 0}).to_list(length=5000)
    by_key, by_name = {}, {}
    for l in links:
        entry = {"key": l["key"], "employee_number": l.get("employee_number"),
                 "staff_name": l.get("staff_name")}
        by_key[l["key"]] = entry
        bare = pyr.base_id(l["key"])
        if bare:
            by_key.setdefault(bare, entry)
        for nm in (l.get("g2c_name"), l.get("staff_name")):
            k = pyr.clean_name(nm)
            if k:
                by_name.setdefault(k, [])
                if entry not in by_name[k]:
                    by_name[k].append(entry)
    staff = await db.staff.find(
        {}, {"_id": 0, "employee_number": 1, "name": 1}).to_list(length=5000)
    return {"key": by_key, "name": by_name}, g2c.build_staff_index(staff)


@app.post("/api/payroll/upload")
async def upload_payroll(file: UploadFile = File(...), _: bool = Depends(require_admin)):
    """Read a Standard Payroll Summary Report and store what each person cost."""
    raw = await file.read()
    return await _ingest_payroll_bytes(raw, file.filename or "")


async def _ingest_payroll_bytes(raw: bytes, filename: str = "") -> dict:
    """A payroll report import, from bytes.

    Shared by the drop zone on the Admin page and the Payroll Inbox that reads
    the emailed report, so the two cannot drift apart. Re-reading the same pay
    run overwrites it rather than doubling it up."""
    if not raw:
        raise HTTPException(status_code=400, detail="That file came through empty.")
    if not (filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(
            status_code=400,
            detail="That needs to be the payroll summary spreadsheet (.xlsx).")

    try:
        people, start, end, warnings = await asyncio.to_thread(
            pyr.parse_payroll_summary, raw)
    except Exception as e:
        logger.exception("payroll parse failed")
        raise HTTPException(status_code=400, detail=f"Couldn't read that file: {e}")

    if not people:
        raise HTTPException(status_code=400,
                            detail="No people found on that report.")
    if not start or not end:
        raise HTTPException(
            status_code=400,
            detail="Couldn't read the pay period off the report, so the hours "
                   "can't be lined up with it. Check the dates line at the top.")

    ts_index, staff_index = await _payroll_indexes()
    now = datetime.now(timezone.utc).isoformat()

    ops, unmatched = [], []
    total = {"gross": 0.0, "employer_nic": 0.0, "employer_pension": 0.0, "cost": 0.0}
    for p in people:
        m = pyr.match_payroll_person(p, ts_index, staff_index)
        for k in total:
            total[k] += p.get(k) or 0.0
        if not m.get("key") and (p.get("cost") or 0) > 0:
            unmatched.append({"payroll_id": p["payroll_id"], "name": p["name"],
                              "dept": p["payroll_dept"], "cost": p["cost"],
                              "note": m.get("note")})
        ops.append(UpdateOne(
            {"period_start": start, "payroll_id": p["payroll_id"]},
            {"$set": {**p, "period_start": start, "period_end": end,
                      "timesheet_key": m.get("key"),
                      "employee_number": m.get("employee_number"),
                      "staff_name": m.get("staff_name"),
                      "matched_by": m.get("matched_by"),
                      "confidence": m.get("confidence"),
                      "note": m.get("note"), "updated_at": now}},
            upsert=True))

    await db.payroll_people.bulk_write(ops, ordered=False)
    await db.payroll_periods.update_one(
        {"period_start": start},
        {"$set": {"period_start": start, "period_end": end,
                  "people": len(people),
                  "gross": round(total["gross"], 2),
                  "employer_nic": round(total["employer_nic"], 2),
                  "employer_pension": round(total["employer_pension"], 2),
                  "cost": round(total["cost"], 2),
                  "warnings": warnings, "uploaded_at": now}},
        upsert=True)
    await db.sync_logs.insert_one({
        "type": "payroll_upload", "timestamp": now, "success": True,
        "message": f"{len(people)} people, £{round(total['cost'], 2)}, {start} to {end}",
    })

    unmatched.sort(key=lambda u: -u["cost"])
    return {
        "success": True, "period_start": start, "period_end": end,
        "people": len(people),
        "gross": round(total["gross"], 2),
        "employer_nic": round(total["employer_nic"], 2),
        "employer_pension": round(total["employer_pension"], 2),
        "cost": round(total["cost"], 2),
        "matched": len(people) - len(unmatched),
        "unmatched": unmatched,
        "unmatched_cost": round(sum(u["cost"] for u in unmatched), 2),
        "warnings": warnings,
    }


@app.get("/api/payroll/periods")
async def payroll_periods(_: bool = Depends(require_admin)):
    """Which pay runs have been uploaded, newest first."""
    rows = await db.payroll_periods.find({}, {"_id": 0}) \
        .sort("period_start", -1).to_list(length=200)
    return {"periods": rows}


@app.get("/api/payroll/rates")
async def payroll_rates(period_start: str = None, _: bool = Depends(require_admin)):
    """Real £ per hour per person for one pay run.

    Cost comes from the payroll report; hours come from the Go2Clock days
    covering EXACTLY the same dates. Where a week is missing the person is
    listed under `no_hours` rather than being given a made-up rate."""
    if not period_start:
        latest = await db.payroll_periods.find_one(
            {}, {"_id": 0}, sort=[("period_start", -1)])
        if not latest:
            return {"period_start": None, "people": [], "totals": {},
                    "message": "No payroll report has been uploaded yet."}
        period_start = latest["period_start"]

    period = await db.payroll_periods.find_one({"period_start": period_start}, {"_id": 0})
    if not period:
        raise HTTPException(status_code=404, detail="No pay run stored for that date.")
    end = period["period_end"]

    rows = await db.payroll_people.find(
        {"period_start": period_start}, {"_id": 0}).to_list(length=5000)

    hours = {}
    async for d in db.timesheet_days.find(
            {"date": {"$gte": period_start, "$lte": end}},
            {"_id": 0, "key": 1, "hours": 1}):
        hours[d["key"]] = hours.get(d["key"], 0) + (d.get("hours") or 0)

    # which weeks of the run we actually hold
    held = set(await db.timesheet_days.distinct(
        "date", {"date": {"$gte": period_start, "$lte": end}}))
    want = set()
    d0 = parse_iso_date(period_start)
    d1 = parse_iso_date(end)
    while d0 <= d1:
        want.add(d0.isoformat())
        d0 += timedelta(days=1)
    missing_days = sorted(want - held)

    people, no_hours = [], []
    for r in rows:
        h = round(hours.get(r.get("timesheet_key") or "", 0), 2)
        out = {"payroll_id": r["payroll_id"], "name": r.get("name"),
               "staff_name": r.get("staff_name"),
               "employee_number": r.get("employee_number"),
               "dept": r.get("payroll_dept"), "cost": r.get("cost"),
               "gross": r.get("gross"), "employer_nic": r.get("employer_nic"),
               "employer_pension": r.get("employer_pension"),
               "hours": h, "rate": round(r["cost"] / h, 2) if h else None,
               "matched_by": r.get("matched_by")}
        (people if h else no_hours).append(out)

    people.sort(key=lambda p: -(p["rate"] or 0))
    no_hours.sort(key=lambda p: -(p["cost"] or 0))
    th = sum(p["hours"] for p in people)
    tc = sum(p["cost"] for p in people)
    return {
        "period_start": period_start, "period_end": end,
        "people": people, "no_hours": no_hours,
        "missing_days": missing_days,
        "complete": not missing_days,
        "totals": {
            "people": len(people), "hours": round(th, 2),
            "cost": round(tc, 2),
            "blended_rate": round(tc / th, 2) if th else None,
            "cost_without_hours": round(sum(p["cost"] or 0 for p in no_hours), 2),
        },
        "warning": (
            f"{len(missing_days)} day(s) of the pay run have no clock records, "
            "so these rates are too high by however many hours are missing. "
            "Upload the Go2Clock weeks covering " f"{period_start} to {end}."
        ) if missing_days else None,
    }


@app.get("/api/payroll/rate-card")
async def payroll_rate_card(period_start: str = None, _: bool = Depends(require_admin)):
    """The costing rates, boiled down: a £/hr for each person we can work
    one out for, a department fallback, and a blended rate for anyone else."""
    data = await payroll_rates(period_start, _=True)
    if not data.get("period_start"):
        return data
    by_person, dept_h, dept_c = {}, {}, {}
    for p in data["people"]:
        if p["employee_number"] and p["rate"]:
            by_person[p["employee_number"]] = p["rate"]
        d = p.get("dept") or "—"
        dept_h[d] = dept_h.get(d, 0) + p["hours"]
        dept_c[d] = dept_c.get(d, 0) + p["cost"]
    return {
        "period_start": data["period_start"], "period_end": data["period_end"],
        "complete": data["complete"], "warning": data.get("warning"),
        "by_person": by_person,
        "by_department": {d: round(dept_c[d] / dept_h[d], 2)
                          for d in dept_h if dept_h[d]},
        "blended": data["totals"]["blended_rate"],
    }



# ---- Costings: hours, fuel and money against crop, field, job and machine --
#
# Three readings meet here, and none of them was collected for this purpose:
#
#   the Daily Work Plan   says WHO was on WHAT job, in WHICH field, for which
#                         crop, on which machine — per half day
#   Go2Clock              says how many hours each person was actually PAID for
#   John Deere telematics says how many hours and litres each MACHINE used
#
# The rules, agreed with Matthew and deliberately dull:
#
#   * A person's PAID hours for a day are split across the jobs they booked
#     that day, in proportion to the halves booked. Paid, not booked — the
#     figure should be what it actually took, not what somebody estimated.
#   * A machine's hours and fuel for a day are split EVENLY across the jobs it
#     was booked on, and the row is tagged `split` so an estimate is never
#     mistaken for a reading.
#   * Where a day names more than one field, that day's share is divided
#     evenly between them. Also tagged.
#   * Anything nobody booked goes to Unallocated. It is never spread about
#     quietly, because that number is the measure of whether the plan is being
#     filled in.
#   * Money is a real £/hr per person off the payroll report. Where there
#     isn't one, the person's department rate is used, then the blended rate,
#     and the response says how much of the cost rests on each.

def _cost_norm(s):
    return re.sub(r"\s+", " ", str(s or "").strip())


def _cost_key(s):
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


class _Bucket:
    __slots__ = ("labour_h", "labour_cost", "machine_h", "idle_h", "fuel_l",
                 "booked_halves", "estimated", "people", "machines", "children")

    def __init__(self):
        self.labour_h = 0.0
        self.labour_cost = 0.0
        self.machine_h = 0.0
        self.idle_h = 0.0
        self.fuel_l = 0.0
        self.booked_halves = 0.0
        self.estimated = False      # any part of this came from an even split
        self.people = set()
        self.machines = set()
        self.children = {}

    def add(self, labour_h=0.0, labour_cost=0.0, machine_h=0.0, idle_h=0.0,
            fuel_l=0.0, halves=0.0, estimated=False, person=None, machine=None):
        self.labour_h += labour_h
        self.labour_cost += labour_cost
        self.machine_h += machine_h
        self.idle_h += idle_h
        self.fuel_l += fuel_l
        self.booked_halves += halves
        if estimated:
            self.estimated = True
        if person:
            self.people.add(person)
        if machine:
            self.machines.add(machine)

    def child(self, name):
        return self.children.setdefault(name, _Bucket())

    def out(self, name, total_h, total_l, keys=()):
        d = {
            "name": name,
            "labour_h": round(self.labour_h, 2),
            "machine_h": round(self.machine_h, 2),
            "idle_h": round(self.idle_h, 2),
            "fuel_l": round(self.fuel_l, 1),
            "people": len(self.people),
            "machines": len(self.machines),
            "half_days": round(self.booked_halves, 1),
            "estimated": self.estimated,
            "pct_hours": round(self.labour_h / total_h * 100, 1) if total_h else 0,
            "pct_fuel": round(self.fuel_l / total_l * 100, 1) if total_l else 0,
            "l_per_h": round(self.fuel_l / self.machine_h, 2) if self.machine_h else None,
            "idle_pct": round(self.idle_h / self.machine_h * 100) if self.machine_h else None,
            "labour_cost": round(self.labour_cost, 2),
        }
        if keys:
            d[keys[0]] = sorted(
                (c.out(n, total_h, total_l, keys[1:])
                 for n, c in self.children.items()),
                key=lambda x: -x["labour_h"])
        return d


async def _costings_workplan_days(fd, ud):
    """Every work-plan row inside the range, as (date, row) pairs. Reads the
    live week, next week and the archive, so a range can cross weeks."""
    docs = []
    cur = await db.workplan.find_one({"key": "current"}, {"_id": 0})
    if cur:
        rows = cur.get("published_rows") or cur.get("draft_rows") or []
        if rows and cur.get("week_start"):
            docs.append((cur["week_start"], rows))
        nxt = cur.get("next_published_rows") or []
        if nxt and cur.get("next_week_start"):
            docs.append((cur["next_week_start"], nxt))
    async for a in db.workplan_archive.find({}, {"_id": 0}):
        if a.get("week_start") and a.get("rows"):
            docs.append((a["week_start"], a["rows"]))

    out = []
    seen = set()
    for ws, rows in docs:
        try:
            monday = parse_iso_date(ws)
        except Exception:
            continue
        for row in rows:
            if row.get("left"):
                continue
            days = row.get("days") or []
            if isinstance(days, dict):
                days = [days.get(str(i)) or days.get(i) for i in range(7)]
            for i, day in enumerate(days[:7]):
                if not day:
                    continue
                d = (monday + timedelta(days=i)).isoformat()
                if d < fd or d > ud:
                    continue
                # the live week and the archive can both hold the same week
                k = (d, row.get("employee_number") or "",
                     _cost_key(row.get("employee_name")))
                if k in seen:
                    continue
                seen.add(k)
                out.append((d, row, day))
    return out


@app.get("/api/costings")
async def costings(from_date: str = None, until_date: str = None,
                   period_start: str = None, _: bool = Depends(require_admin)):
    """Hours, fuel and real cost against crop/department, field, job, machine
    and person, for any span of dates.

    Admin-gated: the cost columns are individual wages.
    """
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/London")).date()

    def pick(s, fallback):
        try:
            return parse_iso_date(s) if s else fallback
        except Exception:
            return fallback

    ud = pick(until_date, today - timedelta(days=1))
    fd = pick(from_date, ud - timedelta(days=6))
    if fd > ud:
        fd, ud = ud, fd
    fds, uds = fd.isoformat(), ud.isoformat()

    # ---- the rate card -----------------------------------------------------
    rates = {"by_person": {}, "by_department": {}, "blended": None}
    try:
        rc = await payroll_rate_card(period_start, _=True)
        if rc.get("period_start"):
            rates = rc
    except Exception as e:
        logger.info(f"Costings: no rate card ({e})")

    def rate_for(number, dept):
        r = rates["by_person"].get(number or "")
        if r:
            return r, "person"
        r = rates.get("by_department", {}).get(dept or "")
        if r:
            return r, "department"
        return rates.get("blended"), "blended"

    # ---- paid hours per person per day ------------------------------------
    paid = {}          # (number|key, date) -> hours
    paid_by_name = {}  # (name key, date) -> hours
    person_dept = {}
    person_name = {}
    async for d in db.timesheet_days.find(
            {"date": {"$gte": fds, "$lte": uds}},
            {"_id": 0, "key": 1, "date": 1, "hours": 1, "employee_number": 1,
             "staff_name": 1, "g2c_name": 1, "dept": 1}):
        h = float(d.get("hours") or 0)
        if h <= 0:
            continue
        num = (d.get("employee_number") or "").strip()
        ident = num or f"K{d.get('key')}"
        paid[(ident, d["date"])] = paid.get((ident, d["date"]), 0) + h
        nm = d.get("staff_name") or d.get("g2c_name")
        if nm:
            paid_by_name[(_cost_key(nm), d["date"])] = ident
            person_name.setdefault(ident, _cost_norm(nm))
        if d.get("dept"):
            person_dept.setdefault(ident, d["dept"])

    # ---- machine hours and fuel per machine per day ------------------------
    links = {}
    serial_names = {}
    async for l in db.machine_links.find({}, {"_id": 0}):
        full = " ".join(x for x in [(l.get("asset_make") or "").strip(),
                                    (l.get("asset_name") or "").strip()] if x)
        for label in {full, (l.get("asset_name") or "").strip(),
                      (l.get("machine_name") or "").strip()}:
            if label:
                links.setdefault(_cost_key(label), l.get("serial"))
        # A serial number means nothing to read, so keep the best name we have
        # for it — the matched asset, else whatever the telematics called it.
        nice = full or (l.get("machine_name") or "").strip()
        if l.get("serial") and nice:
            serial_names[l["serial"]] = nice
    tele_day = {}
    async for m in db.machine_days.find(
            {"date": {"$gte": fds, "$lte": uds}},
            {"_id": 0, "serial": 1, "date": 1, "total_h": 1, "total_l": 1,
             "idle_h": 1, "name": 1}):
        tele_day[(m["serial"], m["date"])] = {
            "h": float(m.get("total_h") or 0),
            "l": float(m.get("total_l") or 0),
            "idle": float(m.get("idle_h") or 0),
            "name": m.get("name"),
        }

    # ---- the bookings -----------------------------------------------------
    plan = await _costings_workplan_days(fds, uds)

    bookings = []          # one per booked half day
    by_person_day = {}     # (ident, date) -> [booking index]
    by_machine_day = {}    # (serial, date) -> [booking index]
    no_number = {}
    for d, row, day in plan:
        number = (row.get("employee_number") or "").strip()
        name = _cost_norm(row.get("employee_name"))
        ident = number or paid_by_name.get((_cost_key(name), d)) or ""
        if not ident:
            no_number[name] = no_number.get(name, 0) + 1
        person_name.setdefault(ident, name)
        dept = _cost_norm(day.get("department")) or "No crop/department"
        fields = [f for f in (day.get("fields") or []) if _cost_norm(f)] or ["No field"]
        machine_label = _cost_norm(row.get("vehicle"))
        team = _cost_norm(row.get("team")) or "No team"
        manager = _cost_norm(row.get("manager")) or "No manager"
        serial = links.get(_cost_key(machine_label)) if machine_label else None

        halves = []
        for half in ("am", "pm"):
            cell = day.get(half) or {}
            job = _cost_norm(cell.get("job"))
            if job:
                halves.append((half, job))
        for half, job in halves:
            i = len(bookings)
            bookings.append({
                "date": d, "half": half, "job": job, "dept": dept,
                "fields": fields, "machine": machine_label or None,
                "team": team, "manager": manager,
                "serial": serial, "ident": ident, "name": name,
                "labour_h": 0.0, "machine_h": 0.0, "fuel_l": 0.0, "idle_h": 0.0,
                "estimated": len(fields) > 1,
            })
            if ident:
                by_person_day.setdefault((ident, d), []).append(i)
            if serial:
                by_machine_day.setdefault((serial, d), []).append(i)

    # ---- labour: paid hours split across the halves booked ----------------
    labour_booked = 0.0
    for (ident, d), idxs in by_person_day.items():
        hours = paid.get((ident, d))
        if not hours:
            continue
        share = hours / len(idxs)
        for i in idxs:
            bookings[i]["labour_h"] = share
        labour_booked += hours

    paid_total = sum(paid.values())
    unalloc_labour = round(paid_total - labour_booked, 2)

    # ---- machines: hours and fuel split evenly ---------------------------
    machine_booked_h = machine_booked_l = 0.0
    for (serial, d), idxs in by_machine_day.items():
        t = tele_day.get((serial, d))
        if not t:
            continue
        n = len(idxs)
        for i in idxs:
            bookings[i]["machine_h"] = t["h"] / n
            bookings[i]["fuel_l"] = t["l"] / n
            bookings[i]["idle_h"] = t["idle"] / n
            if n > 1:
                bookings[i]["estimated"] = True
        machine_booked_h += t["h"]
        machine_booked_l += t["l"]

    tele_total_h = sum(t["h"] for t in tele_day.values())
    tele_total_l = sum(t["l"] for t in tele_day.values())
    booked_machine_days = set(by_machine_day)
    unbooked_machines = {}
    for (serial, d), t in tele_day.items():
        if (serial, d) in booked_machine_days:
            continue
        label = serial_names.get(serial) or t.get("name") or serial
        b = unbooked_machines.setdefault(label, {"h": 0.0, "l": 0.0, "days": 0})
        b["h"] += t["h"]
        b["l"] += t["l"]
        b["days"] += 1

    # ---- money -----------------------------------------------------------
    cost_basis = {"person": 0.0, "department": 0.0, "blended": 0.0, "none": 0.0}
    for b in bookings:
        r, how = rate_for(b["ident"], person_dept.get(b["ident"]))
        c = (b["labour_h"] or 0) * r if r else 0.0
        b["labour_cost"] = c
        cost_basis[how if r else "none"] += c if r else (b["labour_h"] or 0)

    # ---- roll up ---------------------------------------------------------
    #
    # Every list breaks down the same way, because that is how Matthew reads
    # it: open any row and you get the **Crop/Department**, and open one of
    # those and you get the **job**. Where the row IS a crop the second level
    # is the job and the third the field; where the row is a job the third
    # level is the field instead, so you never drill from job to job.
    total_h = sum(b["labour_h"] for b in bookings)
    total_l = sum(b["fuel_l"] for b in bookings)

    dims = {k: {} for k in ("dept", "field", "job", "machine", "person",
                            "team", "manager")}

    def bucket(dim, name):
        return dims[dim].setdefault(name, _Bucket())

    def feed(top, path, **amounts):
        """Add the same amounts to a row and to each level opened under it."""
        top.add(**amounts)
        node = top
        for name in path:
            node = node.child(name)
            node.add(**amounts)

    for b in bookings:
        nf = len(b["fields"])
        common = dict(labour_h=b["labour_h"], labour_cost=b["labour_cost"],
                      machine_h=b["machine_h"], idle_h=b["idle_h"],
                      fuel_l=b["fuel_l"], halves=1.0,
                      estimated=b["estimated"],
                      person=b["ident"] or b["name"], machine=b["machine"])
        # a day naming more than one field splits its share between them
        part = dict(common)
        for k in ("labour_h", "labour_cost", "machine_h", "idle_h", "fuel_l", "halves"):
            part[k] = common[k] / nf

        d_b = bucket("dept", b["dept"])
        j_b = bucket("job", b["job"])
        m_b = bucket("machine", b["machine"] or "No machine")
        p_b = bucket("person", person_name.get(b["ident"]) or b["name"])

        # crop -> job, machine -> crop -> job, person -> crop -> job
        feed(d_b, [b["job"]], **common)
        feed(m_b, [b["dept"], b["job"]], **common)
        feed(p_b, [b["dept"], b["job"]], **common)
        feed(j_b, [b["dept"]], **common)
        # team -> crop -> job, and manager -> team -> crop, so a manager's
        # gangs read one level down from him
        feed(bucket("team", b["team"]), [b["dept"], b["job"]], **common)
        feed(bucket("manager", b["manager"]), [b["team"], b["dept"]], **common)

        for f in b["fields"]:
            # crop -> job -> field, and job -> crop -> field
            d_b.child(b["job"]).child(f).add(**part)
            j_b.child(b["dept"]).child(f).add(**part)
            # field -> crop -> job
            feed(bucket("field", f), [b["dept"], b["job"]], **part)

    def listing(dim, keys=()):
        return sorted((bk.out(n, total_h, total_l, keys)
                       for n, bk in dims[dim].items()),
                      key=lambda x: -x["labour_h"])

    # people: paid against booked
    people_out = []
    idents = set(i for (i, _d) in paid) | set(b["ident"] for b in bookings if b["ident"])
    for ident in idents:
        pd = sum(h for (i, _d), h in paid.items() if i == ident)
        bk = dims["person"].get(person_name.get(ident) or "")
        booked = bk.labour_h if bk else 0.0
        cost = bk.labour_cost if bk else 0.0
        r, how = rate_for(ident, person_dept.get(ident))
        people_out.append({
            "name": person_name.get(ident) or ident,
            "employee_number": ident if not ident.startswith("K") else None,
            "paid_h": round(pd, 2),
            "booked_h": round(booked, 2),
            "pct_booked": round(booked / pd * 100) if pd else None,
            "rate": r,
            "rate_basis": how if r else None,
            "cost": round(pd * r, 2) if r else None,
            "cost_booked": round(cost, 2),
            # opens the same way as every other list: crop, then job
            "crops": (bk.out(person_name.get(ident) or ident, total_h, total_l,
                             ("crops", "jobs")).get("crops") if bk else []),
        })
    people_out.sort(key=lambda p: -(p["paid_h"] or 0))

    return {
        "from": fds, "until": uds,
        "days": (ud - fd).days + 1,
        "rate_card": {
            "period_start": rates.get("period_start"),
            "period_end": rates.get("period_end"),
            "complete": rates.get("complete"),
            "warning": rates.get("warning"),
            "blended": rates.get("blended"),
            "people_with_own_rate": len(rates.get("by_person") or {}),
        },
        "totals": {
            "paid_h": round(paid_total, 2),
            "allocated_h": round(total_h, 2),
            "pct_allocated": round(total_h / paid_total * 100) if paid_total else 0,
            "machine_h": round(tele_total_h, 2),
            "allocated_machine_h": round(machine_booked_h, 2),
            "fuel_l": round(tele_total_l, 1),
            "allocated_fuel_l": round(machine_booked_l, 1),
            "cost": round(sum(b["labour_cost"] for b in bookings), 2),
            "bookings": len(bookings),
            "people_booked": len(set(b["ident"] for b in bookings if b["ident"])),
            "machines_booked": len(set(b["serial"] for b in bookings if b["serial"])),
        },
        "unallocated": {
            "labour_h": unalloc_labour,
            "labour_pct": round(unalloc_labour / paid_total * 100) if paid_total else 0,
            "machine_h": round(tele_total_h - machine_booked_h, 2),
            "fuel_l": round(tele_total_l - machine_booked_l, 1),
            "machines": sorted(
                ({"name": k, "hours": round(v["h"], 2), "litres": round(v["l"], 1),
                  "days": v["days"]} for k, v in unbooked_machines.items()),
                key=lambda x: -x["litres"])[:40],
        },
        "by_dept": listing("dept", ("jobs", "fields")),
        "by_field": listing("field", ("crops", "jobs")),
        "by_job": listing("job", ("crops", "fields")),
        "by_machine": listing("machine", ("crops", "jobs")),
        "by_team": listing("team", ("crops", "jobs")),
        "by_manager": listing("manager", ("teams", "crops")),
        "by_person": people_out,
        "problems": {
            "plan_rows_with_no_employee_number": sorted(
                ({"name": k, "half_days": v} for k, v in no_number.items()),
                key=lambda x: -x["half_days"])[:40],
            "machines_on_the_plan_with_no_telematics": sorted(set(
                b["machine"] for b in bookings
                if b["machine"] and not b["serial"]))[:40],
            "cost_resting_on_a_blended_rate": round(cost_basis["blended"], 2),
            "cost_resting_on_a_department_rate": round(cost_basis["department"], 2),
            "hours_with_no_rate_at_all": round(cost_basis["none"], 2),
        },
    }




# ---- Payroll Inbox: the pay run and the clock hours, straight off an email --
#
# Same idea as the Telematics Inbox, which has been running since v5.6: Power
# Automate saves the ATTACHMENT of an email into a SharePoint folder, and the
# app reads anything new in that folder once an hour.
#
# The difference is that this folder takes two kinds of file and works out
# which is which by its extension:
#
#   .xlsx / .xlsm  ->  Standard Payroll Summary Report  (what each person cost)
#   .csv           ->  Go2Clock weekly timesheet        (hours actually paid)
#
# Both go through exactly the same code as the drop zones on the Admin page,
# so a file that arrives by email lands in the same place as one dropped in by
# hand, and re-reading the same pay run or the same week overwrites rather
# than doubling up.
#
# A file is only marked done when it actually loaded. Anything that fails is
# kept with its reason so it shows on the Admin page instead of disappearing.

PAYROLL_INBOX_FOLDER = os.environ.get(
    "SHAREPOINT_PAYROLL_FOLDER", "General/Apps/Checklist App/Payroll Inbox")


async def _process_payroll_inbox_file(drive_id, item) -> dict:
    """One file in the inbox -> loaded, or a plain reason why not."""
    name = item["name"]
    low = name.lower()
    try:
        raw = await asyncio.to_thread(
            sharepoint_auto_sync.read_file, drive_id, item["id"])
        if not raw:
            return {"name": name, "status": "empty",
                    "message": "That file came through with nothing in it"}

        if low.endswith((".xlsx", ".xlsm")):
            out = await _ingest_payroll_bytes(raw, name)
            return {"name": name, "status": "ok", "kind": "payroll",
                    "period_start": out.get("period_start"),
                    "period_end": out.get("period_end"),
                    "people": out.get("people"),
                    "cost": out.get("cost"),
                    "unmatched": len(out.get("unmatched") or []),
                    "message": (f"Pay run {out.get('period_start')} to "
                                f"{out.get('period_end')} — {out.get('people')} people, "
                                f"£{out.get('cost')}")}

        if low.endswith(".csv"):
            out = await _ingest_timesheet_bytes(raw, name)
            return {"name": name, "status": "ok", "kind": "timesheet",
                    "week_start": out.get("week_start"),
                    "week_end": out.get("week_end"),
                    "people": out.get("worked"),
                    "hours": out.get("total_hours"),
                    "unmatched": len(out.get("unmatched") or []),
                    "message": (f"Week {out.get('week_start')} — "
                                f"{out.get('worked')} people, "
                                f"{out.get('total_hours')} hours")}

        return {"name": name, "status": "ignored",
                "message": "Not a payroll .xlsx or a Go2Clock .csv, so left alone"}

    except HTTPException as e:
        # The shared import code says plainly what was wrong with the file
        return {"name": name, "status": "error", "message": str(e.detail)[:300]}
    except Exception as e:
        logger.error(f"Payroll inbox {name}: {e}")
        return {"name": name, "status": "error", "message": str(e)[:300]}


async def _run_payroll_inbox(force: bool = False) -> dict:
    """Read anything new in the Payroll Inbox. Files already loaded are
    skipped unless force=True."""
    try:
        drive_id, items = await asyncio.to_thread(
            sharepoint_auto_sync.list_folder, PAYROLL_INBOX_FOLDER)
    except Exception as e:
        logger.warning(f"Payroll inbox unreachable: {e}")
        return {"success": False, "results": [],
                "message": (f"Couldn't read the Payroll Inbox folder "
                            f"({PAYROLL_INBOX_FOLDER}): {e}")}

    # Keyed on the name AND when it arrived, not the name alone: the payroll
    # report is very likely to be called the same thing every pay run, and
    # keying on the name would make the app skip every one after the first.
    done = set()
    if not force:
        async for d in db.payroll_files.find(
                {"status": "ok"}, {"_id": 0, "name": 1, "arrived": 1}):
            done.add((d["name"], d.get("arrived")))

    results = []
    for item in items:
        if (item["name"], item.get("modified")) in done:
            continue
        if item["name"].startswith("~$"):      # Excel's own lock files
            continue
        res = await _process_payroll_inbox_file(drive_id, item)
        res["processed_at"] = datetime.now(timezone.utc).isoformat()
        res["size"] = item.get("size")
        res["arrived"] = item.get("modified")
        await db.payroll_files.update_one(
            {"name": res["name"]}, {"$set": res}, upsert=True)
        results.append(res)

    loaded = sum(1 for r in results if r["status"] == "ok")
    if results:
        await db.sync_logs.insert_one({
            "type": "scheduled_payroll_inbox",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "success": loaded > 0,
            "message": f"{loaded} of {len(results)} new payroll file(s) read",
        })
    return {"success": True, "new_files": len(results), "loaded": loaded,
            "results": results, "folder": PAYROLL_INBOX_FOLDER}


async def scheduled_payroll_inbox():
    try:
        out = await _run_payroll_inbox()
        if out.get("new_files"):
            logger.info(f"Payroll inbox: {out['loaded']} of {out['new_files']} loaded")
    except Exception as e:
        logger.error(f"Payroll inbox error: {e}")


@app.get("/api/admin/payroll-inbox")
async def payroll_inbox_status(_: bool = Depends(require_admin)):
    """What is in the folder and what became of it."""
    try:
        _drive, items = await asyncio.to_thread(
            sharepoint_auto_sync.list_folder, PAYROLL_INBOX_FOLDER)
        reachable, problem = True, None
    except Exception as e:
        items, reachable, problem = [], False, str(e)[:300]

    seen = {d["name"]: d async for d in db.payroll_files.find({}, {"_id": 0})}
    files = []
    for it in sorted(items, key=lambda x: x.get("modified") or "", reverse=True)[:40]:
        rec = seen.get(it["name"]) or {}
        files.append({
            "name": it["name"],
            "arrived": it.get("modified"),
            "size": it.get("size"),
            "status": rec.get("status") or "not read yet",
            "message": rec.get("message"),
            "kind": rec.get("kind"),
        })
    return {
        "folder": PAYROLL_INBOX_FOLDER,
        "reachable": reachable,
        "problem": problem,
        "files": files,
        "loaded": sum(1 for f in files if f["status"] == "ok"),
        "waiting": sum(1 for f in files if f["status"] == "not read yet"),
        "failed": sum(1 for f in files if f["status"] in ("error", "empty")),
    }


@app.post("/api/admin/payroll-inbox/process-now")
@app.get("/api/admin/payroll-inbox/process-now")
async def payroll_inbox_process_now(force: bool = False,
                                    _: bool = Depends(require_admin)):
    """Read the inbox now rather than waiting for the hour. GET as well as
    POST, because a browser address bar sends GET."""
    return await _run_payroll_inbox(force=force)


# ---- Birthdays ------------------------------------------------------------
#
# Off the Name List's Date of Birth column, added Oct 2026. Two things happen
# and both look after themselves:
#
#   * whoever's birthday it is gets named on the rolling banner, all day
#   * that person gets a full-screen page the first time they open the app
#
# No age and no date are ever shown, and `backend/birthdays.py` only stores
# the day and the month, so the app cannot work one out. Nobody's birthday
# means nothing appears at all.


async def _birthday_people_today():
    """Everyone whose birthday is today, UK date. Cheap: one indexed read on
    the two 'MM-DD' keys rather than a scan of the whole staff list."""
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/London")).date()
    keys = bd.keys_for(today)
    staff = await db.staff.find(
        {"birthday": {"$in": keys}},
        {"_id": 0, "employee_number": 1, "name": 1, "birthday": 1, "active": 1}
    ).to_list(length=500)
    return bd.whose_birthday(staff, today), today


@app.get("/api/birthdays/today")
async def birthdays_today():
    """Names only — never a date, never a number."""
    people, today = await _birthday_people_today()
    names = [p["name"] for p in people]
    return {"date": today.isoformat(), "names": names,
            "banner": bd.banner_text(names)}


@app.get("/api/birthdays/mine/{employee_number}")
async def birthday_mine(employee_number: str):
    """Should this person get the celebration page right now?

    `show` is only true on their birthday and only until they have seen it,
    so the page cannot come back at them later in the day.
    """
    people, today = await _birthday_people_today()
    me = next((p for p in people
               if p["employee_number"] == str(employee_number).strip()), None)
    if not me:
        return {"show": False}
    seen = await db.birthday_seen.find_one(
        {"employee_number": me["employee_number"], "year": today.year})
    others = [p["name"] for p in people if p["name"] != me["name"]]
    return {
        "show": not seen,
        "first_name": me["first_name"],
        "name": me["name"],
        "sharing_with": others,
        "sharing_line": bd.sharing_line(others),
        "year": today.year,
    }


@app.post("/api/birthdays/seen/{employee_number}")
async def birthday_seen(employee_number: str):
    """They've closed it. Stored against the person and the year, so it shows
    once a year and no more."""
    from zoneinfo import ZoneInfo
    year = datetime.now(ZoneInfo("Europe/London")).date().year
    number = str(employee_number).strip()
    if not number:
        raise HTTPException(status_code=400, detail="No employee number given.")
    await db.birthday_seen.update_one(
        {"employee_number": number, "year": year},
        {"$set": {"employee_number": number, "year": year,
                  "seen_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True)
    return {"success": True}


@app.get("/api/birthdays/summary")
async def birthdays_summary():
    """How much of the Name List has a date of birth, and who hasn't. Names
    only — no dates, so this is no more revealing than the staff list the app
    already shows, and it is the bit that needs acting on."""
    staff = await db.staff.find(
        {"$or": [{"active": True}, {"active": {"$exists": False}}]},
        {"_id": 0, "name": 1, "birthday": 1}).to_list(length=2000)
    missing = sorted(bd.pretty_name(s.get("name")) for s in staff
                     if not (s.get("birthday") or "").strip())
    people, today = await _birthday_people_today()
    return {
        "total": len(staff),
        "with_a_birthday": len(staff) - len(missing),
        "missing": missing,
        "today": [p["name"] for p in people],
        "date": today.isoformat(),
    }


@app.get("/api/admin/birthdays")
async def admin_birthdays(_: bool = Depends(require_admin)):
    """What the app knows, for checking the Name List against. Day and month
    only — there is no year stored to show."""
    from zoneinfo import ZoneInfo
    from datetime import date as _date
    today = datetime.now(ZoneInfo("Europe/London")).date()
    staff = await db.staff.find(
        {"$or": [{"active": True}, {"active": {"$exists": False}}]},
        {"_id": 0, "employee_number": 1, "name": 1, "birthday": 1}
    ).to_list(length=2000)
    MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    def label(key):
        m, d = int(key[:2]), int(key[3:])
        return f"{d} {MONTHS[m]}"

    def days_away(key):
        m, d = int(key[:2]), int(key[3:])
        for year in (today.year, today.year + 1):
            try:
                nxt = _date(year, m, d)
            except ValueError:          # 29 Feb in a normal year
                nxt = _date(year, 2, 28)
            if nxt >= today:
                return (nxt - today).days
        return None

    have, missing = [], []
    for s in staff:
        nm = bd.pretty_name(s.get("name"))
        key = (s.get("birthday") or "").strip()
        if key:
            have.append({"name": nm, "employee_number": s.get("employee_number"),
                         "birthday": label(key), "key": key,
                         "days_away": days_away(key)})
        else:
            missing.append({"name": nm, "employee_number": s.get("employee_number")})
    have.sort(key=lambda x: (x["days_away"] is None, x["days_away"]))
    missing.sort(key=lambda x: x["name"])
    people, _today = await _birthday_people_today()
    return {
        "today": [p["name"] for p in people],
        "next_up": have[:12],
        "with_a_birthday": len(have),
        "no_birthday_on_the_name_list": missing,
        "note": ("Only the day and month are stored — the year is thrown away "
                 "when the Name List is read, so no age can be shown."),
    }


# ---- News banner (rolling ticker on the dashboard and login screen) ----

NEWS_STYLES = {"normal", "good", "celebrate", "grow", "flash", "urgent"}


def _news_live(items):
    """Only what should be rolling right now: ticked on, and not past its
    finish date (UK date, finish day inclusive)."""
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/London")).date().isoformat()
    live = []
    for it in items or []:
        if not it.get("active", True):
            continue
        if not (it.get("text") or "").strip():
            continue
        ends = (it.get("ends_on") or "").strip()
        if ends and ends < today:
            continue
        live.append({
            "id": it.get("id"),
            "text": it["text"].strip(),
            "style": it.get("style") if it.get("style") in NEWS_STYLES else "normal",
        })
    return live


@app.get("/api/news-banner")
async def get_news_banner():
    """What the ticker should show. Deliberately open — the login screen
    shows it too, before anyone has signed in.

    Whoever's birthday it is goes on the FRONT, built fresh on every call and
    never stored: nothing to type in, nothing to remember to take off again,
    and it disappears by itself at midnight."""
    doc = await db.news_banner.find_one({"key": "current"}, {"_id": 0})
    items = _news_live((doc or {}).get("items", []))
    try:
        people, _today = await _birthday_people_today()
        text = bd.banner_text([p["name"] for p in people])
        if text:
            items = [{"id": "birthday", "text": text, "style": "celebrate"}] + items
    except Exception as e:
        logger.info(f"Birthday banner skipped: {e}")
    return {"items": items, "updated_at": (doc or {}).get("updated_at")}


@app.get("/api/news-banner/all")
async def get_news_banner_all():
    """Everything for the editor, expired and switched-off included."""
    doc = await db.news_banner.find_one({"key": "current"}, {"_id": 0})
    return {
        "items": (doc or {}).get("items", []),
        "updated_at": (doc or {}).get("updated_at"),
        "updated_by": (doc or {}).get("updated_by"),
    }


class NewsBannerItem(BaseModel):
    id: Optional[str] = None
    text: str = ""
    style: str = "normal"
    active: bool = True
    ends_on: Optional[str] = None  # YYYY-MM-DD, inclusive; blank = runs until switched off


class NewsBannerSave(BaseModel):
    items: List[NewsBannerItem] = []
    updated_by: Optional[str] = None


@app.post("/api/news-banner")
async def save_news_banner(payload: NewsBannerSave):
    """Replace the whole list — the editor saves all rows at once."""
    cleaned = []
    for it in payload.items[:60]:
        text = (it.text or "").strip()[:300]
        if not text:
            continue
        ends = (it.ends_on or "").strip()
        if ends:
            try:
                ends = parse_iso_date(ends).isoformat()
            except Exception:
                raise HTTPException(
                    status_code=400,
                    detail=f"'{it.ends_on}' isn't a date I can read — use the date picker.",
                )
        cleaned.append({
            "id": it.id or str(uuid.uuid4()),
            "text": text,
            "style": it.style if it.style in NEWS_STYLES else "normal",
            "active": bool(it.active),
            "ends_on": ends or None,
        })
    now = datetime.now(timezone.utc).isoformat()
    await db.news_banner.update_one(
        {"key": "current"},
        {"$set": {"items": cleaned, "updated_at": now, "updated_by": payload.updated_by}},
        upsert=True,
    )
    return {"success": True, "saved": len(cleaned), "live_now": len(_news_live(cleaned)), "updated_at": now}


@app.get("/api/dashboard/checks-by-day")
async def get_checks_by_day(days: int = 6):
    """Counts of completed checks per check type per day, for the last <days>
    calendar days (UK time, today included as the last day). Used by the
    dashboard's Check Figures section."""
    from zoneinfo import ZoneInfo
    uk = ZoneInfo("Europe/London")
    days = max(1, min(days, 14))
    today_uk = datetime.now(uk).date()
    day_list = [today_uk - timedelta(days=i) for i in range(days - 1, -1, -1)]
    start_utc = datetime.combine(day_list[0], datetime.min.time(), tzinfo=uk).astimezone(timezone.utc)
    # completed_at is stored as an ISO *string* on every record, so comparing it
    # against a datetime in Mongo matches nothing at all — BSON never compares a
    # String to a Date. Compare as a string, keeping the datetime arm for any
    # record that was written as a real date. The bound is pulled back one day
    # so late-evening UTC records belonging to a UK day aren't missed; the loop
    # below discards anything outside the window.
    start_str = (day_list[0] - timedelta(days=1)).isoformat()

    # Pseudo-checklists that aren't real machine checks
    excluded = {"MACHINE ADD", "NEW MACHINE"}

    counts = {}
    day_totals = {d.isoformat(): 0 for d in day_list}
    cursor = db.checklists.find(
        {"$or": [
            {"completed_at": {"$gte": start_str}},
            {"completed_at": {"$gte": start_utc}},
        ]},
        {"_id": 0, "completed_at": 1, "check_type": 1},
    )
    async for doc in cursor:
        completed = doc.get("completed_at")
        if isinstance(completed, str):
            try:
                completed = datetime.fromisoformat(completed.replace("Z", "+00:00"))
            except ValueError:
                continue
        if completed is None:
            continue
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=timezone.utc)
        day_key = completed.astimezone(uk).date().isoformat()
        if day_key not in day_totals:
            continue
        ct = doc.get("check_type") or "Unknown"
        if isinstance(ct, dict):
            ct = ct.get("check_type") or "Unknown"
        ct = str(ct).strip()
        if ct.upper() in excluded:
            continue
        counts.setdefault(ct, {})
        counts[ct][day_key] = counts[ct].get(day_key, 0) + 1
        day_totals[day_key] += 1

    today_key = today_uk.isoformat()
    today_by_type = {ct: per_day[today_key] for ct, per_day in counts.items() if per_day.get(today_key)}
    return {
        "days": [
            {"date": d.isoformat(), "label": d.strftime("%a %d %b"), "is_today": d == today_uk}
            for d in day_list
        ],
        "types": sorted(counts.keys(), key=lambda t: -sum(counts[t].values())),
        "counts": counts,
        "day_totals": day_totals,
        "today_by_type": today_by_type,
        "today_total": day_totals.get(today_key, 0),
    }

SERVICING_CHECK_TYPES = ["pre_service_check", "workshop_service"]

def category_filter(category: Optional[str]) -> dict:
    """'servicing' = service sheets + workshop services; 'checks' = everything else (GENERAL REPAIR lives on the Repairs page)"""
    if category == "servicing":
        return {"check_type": {"$in": SERVICING_CHECK_TYPES}}
    if category == "checks":
        return {"check_type": {"$nin": SERVICING_CHECK_TYPES + ["GENERAL REPAIR"]}}
    return {}

def build_checklist_query(category: Optional[str] = None, check_type: Optional[str] = None,
                          make: Optional[str] = None, model: Optional[str] = None, today: bool = False,
                          date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
    """Shared Mongo filter for the checklist list + exports (check_type may be comma-separated;
    date_from / date_to are inclusive YYYY-MM-DD strings compared against the ISO completed_at)"""
    query = category_filter(category)
    if check_type:
        check_types = [ct.strip() for ct in check_type.split(',') if ct.strip()]
        query["check_type"] = {"$in": check_types} if len(check_types) > 1 else check_types[0]
    if make:
        query["machine_make"] = make
    if model:
        query["machine_model"] = model
    if today:
        query["completed_at"] = {"$regex": f"^{datetime.now(timezone.utc).date().isoformat()}"}
    elif date_from or date_to:
        date_query = {}
        if date_from:
            date_query["$gte"] = parse_iso_date(date_from).isoformat()
        if date_to:
            date_query["$lt"] = (parse_iso_date(date_to) + timedelta(days=1)).isoformat()
        query["completed_at"] = date_query
    return query

def parse_iso_date(value: str):
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid date '{value}' - use YYYY-MM-DD")

# List endpoints never ship photo binaries (a single check can carry 10MB+ of base64) - photo
# entries keep their id/timestamp so the UI can show a count; GET /api/checklists/{id} returns the full record.
LIST_PROJECTION = {"_id": 0, "checklist_items.photos.data": 0, "workshop_photos.data": 0}
NO_PHOTOS_PROJECTION = {"_id": 0, "checklist_items.photos": 0, "workshop_photos": 0}

@app.get("/api/checklists/count")
async def count_checklists(check_type: str = None, category: str = None, make: str = None, model: str = None, today: bool = False,
                           date_from: str = None, date_to: str = None):
    """Total number of records matching the same filters as the list / exports"""
    return {"count": await db.checklists.count_documents(build_checklist_query(category, check_type, make, model, today, date_from, date_to))}

@app.get("/api/checklists", response_model=List[ChecklistResponse])
async def get_checklists(limit: int = 100, skip: int = 0, check_type: str = None, category: str = None,
                         make: str = None, model: str = None, date_from: str = None, date_to: str = None):
    """Get checklists with pagination - optimized for speed"""
    query = build_checklist_query(category, check_type, make, model, False, date_from, date_to)
    
    # Enforce reasonable limits
    limit = min(limit, 500)  # Max 500 at a time
    
    try:
        checklists = await db.checklists.find(query, LIST_PROJECTION).sort("completed_at", -1).skip(skip).limit(limit).to_list(length=limit)
        
        # Parse datetime strings - simplified
        for checklist in checklists:
            if checklist.get('completed_at') and isinstance(checklist['completed_at'], str):
                try:
                    checklist['completed_at'] = datetime.fromisoformat(checklist['completed_at'].replace('Z', '+00:00'))
                except ValueError:
                    pass  # Keep as string if parsing fails
        
        return checklists
    except Exception as e:
        print(f"Error in get_checklists: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/checklists/today")
async def get_todays_checklists(category: str = None):
    """Get today's checklists - fast dedicated endpoint"""
    today = datetime.now(timezone.utc).date().isoformat()
    
    # Use regex to match today's date regardless of time format
    checklists = await db.checklists.find(
        {"completed_at": {"$regex": f"^{today}"}, **category_filter(category)},
        LIST_PROJECTION
    ).sort("completed_at", -1).to_list(length=100)
    
    # Parse datetime strings
    for checklist in checklists:
        if checklist.get('completed_at') and isinstance(checklist['completed_at'], str):
            try:
                checklist['completed_at'] = datetime.fromisoformat(checklist['completed_at'].replace('Z', '+00:00'))
            except ValueError:
                pass
    
    return checklists

@app.get("/api/checklists/by-machine")
async def get_checklists_by_machine(make: str = None, name: str = None, limit: int = 100, skip: int = 0):
    """Get checklists for a specific machine with pagination for better performance"""
    query = {}
    if make:
        query["machine_make"] = make
    if name:
        query["machine_model"] = name
    
    checklists = await db.checklists.find(query, LIST_PROJECTION).sort("completed_at", -1).skip(skip).limit(limit).to_list(length=limit)
    
    # Get total count for pagination info
    total = await db.checklists.count_documents(query)
    
    return {
        "checklists": checklists,
        "total": total,
        "limit": limit,
        "skip": skip,
        "has_more": skip + len(checklists) < total
    }

@app.get("/api/checklists/machine-history")
async def get_machine_history(make: str, model: str, limit: int = 30):
    """Service history for one machine: Pre Service Checks, Workshop Services and any check that found a fault"""
    query = {
        "machine_make": make,
        "machine_model": model,
        "$or": [
            {"check_type": {"$in": SERVICING_CHECK_TYPES}},
            {"checklist_items": {"$elemMatch": {"status": "unsatisfactory"}}},
        ],
    }
    limit = min(limit, 100)
    records = await db.checklists.find(query, LIST_PROJECTION).sort("completed_at", -1).limit(limit).to_list(length=limit)
    total = await db.checklists.count_documents(query)
    last_service = next((r for r in records if r.get("check_type") in SERVICING_CHECK_TYPES), None)
    return {
        "records": records,
        "total": total,
        "last_service_at": last_service.get("completed_at") if last_service else None,
    }

@app.get("/api/checklists/{checklist_id}", response_model=ChecklistResponse)
async def get_checklist(checklist_id: str):
    checklist = await db.checklists.find_one({"id": checklist_id}, {"_id": 0})
    if not checklist:
        raise HTTPException(status_code=404, detail="Checklist not found")
    
    # Parse datetime string back to datetime object
    if isinstance(checklist['completed_at'], str):
        checklist['completed_at'] = datetime.fromisoformat(checklist['completed_at'])
    
    return ChecklistResponse(**checklist)

@app.get("/api/checklists-with-repairs")
async def get_checklists_with_repairs(limit: int = 50, skip: int = 0):
    """Get checklists that have unsatisfactory items OR are GENERAL REPAIR records"""
    # Build query to get checklists with unsatisfactory items or GENERAL REPAIR
    query = {
        "$or": [
            {"check_type": "GENERAL REPAIR"},
            {"checklist_items.status": "unsatisfactory"}
        ]
    }
    
    checklists = await db.checklists.find(query, LIST_PROJECTION).sort("completed_at", -1).skip(skip).limit(limit).to_list(length=limit)
    
    # Parse datetime strings
    for checklist in checklists:
        if isinstance(checklist.get('completed_at'), str):
            checklist['completed_at'] = datetime.fromisoformat(checklist['completed_at'])
    
    return checklists

# ============ OLD SharePoint OAuth Endpoints (Deprecated) ============
# These endpoints use user OAuth flow which requires manual authentication.
# Now replaced by SharePoint Auto-Sync with client credentials (app-only auth).
# Keeping them commented for reference but they won't work in production.

# @app.get("/api/admin/sharepoint/auth-url")
# @app.post("/api/admin/sharepoint/callback")
# @app.get("/api/admin/sharepoint/test")
# @app.post("/api/admin/sharepoint/sync-staff")

class AuthCallbackRequest(BaseModel):
    auth_code: str

# OLD SharePoint sync endpoints removed - now using SharePoint Auto-Sync with client credentials

@app.post("/api/admin/upload-staff-file")
async def upload_staff_file(file: UploadFile = File(...)):
    """Upload and process staff with employee numbers from Excel file"""
    try:
        import openpyxl
        from io import BytesIO
        
        # Read file content
        file_content = await file.read()
        print(f"[STAFF UPLOAD] File received: {file.filename}, size: {len(file_content)} bytes")
        
        # Load the Excel file
        workbook = openpyxl.load_workbook(BytesIO(file_content))
        sheet = workbook[workbook.sheetnames[0]]  # Use first sheet, not active
        print(f"[STAFF UPLOAD] Sheet name: {workbook.sheetnames[0]}, max_row: {sheet.max_row}, max_col: {sheet.max_column}")
        
        # Get headers and find name/employee number/workshop control/admin control/manager control columns
        headers = [str(cell.value).strip().lower() if cell.value else '' for cell in sheet[1]]
        print(f"[STAFF UPLOAD] Headers found: {headers}")
        
        name_col = None
        number_col = None
        workshop_col = None
        admin_col = None
        manager_col = None
        dob_col = bd.find_dob_column(headers)
        
        for i, header in enumerate(headers):
            # Check for employee number column FIRST (more specific match)
            if ('employee' in header and 'number' in header) or header == 'emp no' or header == 'emp number' or header == 'employee_number':
                number_col = i
            elif 'name' in header and 'employee' not in header:
                name_col = i
            elif 'workshop' in header and 'control' in header:
                workshop_col = i
            elif 'admin' in header and 'control' in header:
                admin_col = i
            elif 'manager' in header:  # Accept "Manager" or "Manager Control"
                manager_col = i
        
        # If we didn't find employee number yet, look for other patterns (but NOT phone number)
        if number_col is None:
            for i, header in enumerate(headers):
                if ('number' in header or 'emp' in header) and 'phone' not in header and 'tel' not in header and 'mob' not in header:
                    number_col = i
                    break
        
        print(f"[STAFF UPLOAD] Column mapping - name_col: {name_col}, number_col: {number_col}, workshop_col: {workshop_col}, admin_col: {admin_col}, manager_col: {manager_col}")
        
        # Fallback: assume first column is names, second is numbers
        if name_col is None:
            name_col = 0
            print(f"[STAFF UPLOAD] Using fallback name_col: 0")
        if number_col is None and len(headers) > 1:
            number_col = 1
            print(f"[STAFF UPLOAD] Using fallback number_col: 1")
        
        if number_col is None:
            raise HTTPException(status_code=400, detail="Could not find Employee Number column. Please ensure your Excel has both Name and Employee Number columns.")
        
        # Extract staff data
        staff_data = []
        rows_processed = 0
        rows_skipped = 0
        for row in sheet.iter_rows(min_row=2, values_only=True):  # Skip header
            rows_processed += 1
            if row and len(row) > max(name_col, number_col):
                name = str(row[name_col]).strip() if row[name_col] else ''
                emp_number = str(row[number_col]).strip() if row[number_col] else ''
                workshop_control = None
                admin_control = None
                manager_control = None
                
                if workshop_col is not None and len(row) > workshop_col and row[workshop_col]:
                    workshop_control = str(row[workshop_col]).strip().lower()
                
                if admin_col is not None and len(row) > admin_col and row[admin_col]:
                    admin_control = str(row[admin_col]).strip().lower()
                
                if manager_col is not None and len(row) > manager_col and row[manager_col]:
                    manager_control = str(row[manager_col]).strip().lower()
                
                birthday = None
                if dob_col is not None and len(row) > dob_col:
                    birthday = bd.from_cell(row[dob_col])

                if name and emp_number and name.lower() not in ['name', 'staff', 'employee']:
                    staff_data.append({
                        "name": name,
                        "employee_number": emp_number,
                        "active": True,
                        "workshop_control": workshop_control,
                        "admin_control": admin_control,
                        "manager_control": manager_control,
                        "birthday": birthday
                    })
                else:
                    rows_skipped += 1
                    if rows_processed <= 5:
                        print(f"[STAFF UPLOAD] Skipped row {rows_processed}: name='{name}', emp_number='{emp_number}'")
            else:
                rows_skipped += 1
        
        print(f"[STAFF UPLOAD] Rows processed: {rows_processed}, valid staff: {len(staff_data)}, skipped: {rows_skipped}")
        
        if not staff_data:
            raise HTTPException(status_code=400, detail=f"No valid staff data found. Processed {rows_processed} rows but none had valid Name and Employee Number. Headers found: {headers}")
        
        # Idempotent upsert - never hard-deletes; staff missing from the file are marked inactive
        sync_stats = await upsert_staff(db, staff_data)
        bd_stats = await bd.save(
            db, [(p.get("employee_number"), p.get("birthday")) for p in staff_data])
        print(f"[STAFF UPLOAD] {sync_stats} {bd_stats}")
        
        return {
            "message": f"Successfully uploaded {len(staff_data)} staff members ({sync_stats['added']} added, {sync_stats['updated']} updated, {sync_stats['deactivated']} deactivated)",
            "count": len(staff_data),
            **sync_stats,
            **bd_stats,
            "preview": staff_data[:5],
            "debug": {
                "headers_found": headers,
                "rows_processed": rows_processed,
                "rows_skipped": rows_skipped
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        print(f"[STAFF UPLOAD ERROR] {str(e)}")
        print(traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"Failed to process staff file: {str(e)}")


# ============ SharePoint Auto-Sync Endpoints ============

@app.get("/api/admin/sharepoint/test-connection")
async def test_sharepoint_connection():
    """Test the SharePoint connection and return file info"""
    try:
        result = sharepoint_auto_sync.test_connection()
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Connection test failed: {str(e)}")

@app.get("/api/admin/sharepoint/debug-env")
async def debug_sharepoint_env():
    """Debug endpoint to check if Azure environment variables are set (without revealing secrets)"""
    import os
    return {
        "AZURE_CLIENT_ID_SET": bool(os.environ.get('AZURE_CLIENT_ID')),
        "AZURE_CLIENT_ID_LENGTH": len(os.environ.get('AZURE_CLIENT_ID', '')),
        "AZURE_CLIENT_SECRET_SET": bool(os.environ.get('AZURE_CLIENT_SECRET')),
        "AZURE_CLIENT_SECRET_LENGTH": len(os.environ.get('AZURE_CLIENT_SECRET', '')),
        "AZURE_TENANT_ID_SET": bool(os.environ.get('AZURE_TENANT_ID')),
        "AZURE_TENANT_ID_LENGTH": len(os.environ.get('AZURE_TENANT_ID', '')),
        "SHAREPOINT_SITE_URL": os.environ.get('SHAREPOINT_SITE_URL', 'NOT SET'),
        "SHAREPOINT_STAFF_FILENAME": os.environ.get('SHAREPOINT_STAFF_FILENAME', 'NOT SET'),
        "SHAREPOINT_ASSETS_FILENAME": os.environ.get('SHAREPOINT_ASSETS_FILENAME', 'NOT SET'),
        "SHAREPOINT_WORKPLAN_FILENAME": os.environ.get('SHAREPOINT_WORKPLAN_FILENAME', 'NOT SET'),
        "IN_USE": {
            "site_url": sharepoint_auto_sync.site_url,
            "folder_path": sharepoint_auto_sync.folder_path,
            "library_name": os.environ.get('SHAREPOINT_LIBRARY_NAME', '(Documents, by default)'),
            "staff_file": sharepoint_auto_sync.staff_filename,
            "assets_file": sharepoint_auto_sync.assets_filename,
            "workplan_file": WORKPLAN_XLSX_FILENAME,
        },
        "SCHEDULE": "Name List + AssetList hourly at :05, FieldPlan/FieldMap at :15, DailyWorkPlan at :35 (UK time)",
    }


@app.get("/api/admin/sync-log")
async def get_recent_sync_log(limit: int = 20):
    """The last few automatic syncs — what ran, when, and whether it worked.
    Handy for checking the hourly jobs are actually firing."""
    limit = max(1, min(limit, 100))
    logs = await db.sync_logs.find({}, {"_id": 0}).sort("timestamp", -1).to_list(length=limit)
    return {"count": len(logs), "logs": logs}

@app.post("/api/admin/sharepoint/sync-now")
async def trigger_sharepoint_sync():
    """Manually trigger a SharePoint staff sync"""
    try:
        result = await sharepoint_auto_sync.sync_staff_list(db)
        
        # Log the sync
        await db.sync_logs.insert_one({
            'type': 'manual_staff',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': result.get('success', False),
            'message': result.get('message', ''),
            'count': result.get('count', 0)
        })
        
        if result.get('success'):
            return result
        else:
            raise HTTPException(status_code=500, detail=result.get('message', 'Sync failed'))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync failed: {str(e)}")

@app.post("/api/admin/sharepoint/sync-assets")
async def trigger_assets_sync():
    """Manually trigger a SharePoint assets sync"""
    try:
        result = await sharepoint_auto_sync.sync_assets_list(db)
        
        # Log the sync
        await db.sync_logs.insert_one({
            'type': 'manual_assets',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': result.get('success', False),
            'message': result.get('message', ''),
            'assets_count': result.get('assets_count', 0),
            'templates_count': result.get('templates_count', 0)
        })
        
        if result.get('success'):
            return result
        else:
            raise HTTPException(status_code=500, detail=result.get('message', 'Sync failed'))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync failed: {str(e)}")

@app.post("/api/admin/sharepoint/sync-all")
async def trigger_full_sync():
    """Manually trigger a full SharePoint sync (staff + assets)"""
    try:
        result = await sharepoint_auto_sync.sync_all(db)
        
        # Log the sync
        await db.sync_logs.insert_one({
            'type': 'manual_all',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'success': result.get('success', False),
            'message': f"Staff: {result.get('staff', {}).get('message', 'N/A')}, Assets: {result.get('assets', {}).get('message', 'N/A')}",
            'staff_count': result.get('staff', {}).get('count', 0),
            'assets_count': result.get('assets', {}).get('assets_count', 0),
            'templates_count': result.get('assets', {}).get('templates_count', 0)
        })
        
        if result.get('success'):
            return result
        else:
            raise HTTPException(status_code=500, detail=result.get('message', 'Sync failed'))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync failed: {str(e)}")

@app.get("/api/admin/sharepoint/sync-status")
async def get_sync_status():
    """Get the status of SharePoint sync including last sync time and next scheduled sync"""
    try:
        # Get last sync log
        last_sync = await db.sync_logs.find_one(
            {},
            sort=[('timestamp', -1)]
        )
        
        # Get scheduler job info
        job = scheduler.get_job('daily_staff_sync')
        next_run = job.next_run_time.isoformat() if job and job.next_run_time else None
        
        return {
            'last_sync': {
                'timestamp': last_sync.get('timestamp') if last_sync else None,
                'success': last_sync.get('success') if last_sync else None,
                'message': last_sync.get('message') if last_sync else None,
                'count': last_sync.get('count') if last_sync else None,
                'type': last_sync.get('type') if last_sync else None
            } if last_sync else None,
            'next_scheduled_sync': next_run,
            'scheduler_running': scheduler.running
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get sync status: {str(e)}")

@app.get("/api/admin/sharepoint/sync-logs")
async def get_sync_logs(limit: int = 10):
    """Get recent sync logs"""
    try:
        logs = await db.sync_logs.find(
            {},
            {'_id': 0}
        ).sort('timestamp', -1).limit(limit).to_list(length=limit)
        return logs
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get sync logs: {str(e)}")


@app.get("/api/admin/template-diagnostics")
async def get_template_diagnostics():
    """Diagnostic endpoint to verify template-to-asset mappings"""
    try:
        # Get all unique check_types from active assets
        assets = await db.assets.find(ACTIVE_ASSETS, {"_id": 0, "check_type": 1, "name": 1}).to_list(length=10000)
        check_type_counts = {}
        for a in assets:
            ct = a.get('check_type', 'unknown')
            check_type_counts[ct] = check_type_counts.get(ct, 0) + 1
        
        # Get all templates
        templates = await db.checklist_templates.find({}, {"_id": 0}).to_list(length=100)
        template_info = []
        for t in templates:
            items = t.get('items', [])
            template_info.append({
                'check_type': t.get('check_type'),
                'sheet_name': t.get('sheet_name'),
                'item_count': len(items),
                'first_3_items': [i.get('item', '') for i in items[:3]],
                'updated_at': t.get('updated_at'),
                'assets_using_this': check_type_counts.get(t.get('check_type'), 0)
            })
        
        # Find check_types with no template
        template_types = set(t.get('check_type') for t in templates)
        missing_templates = [ct for ct in check_type_counts if ct not in template_types]

        service_templates = [{
            'check_type': t.get('check_type') or f"make: {t.get('make')}",
            'name': t.get('name'),
            'sheet_name': t.get('sheet_name'),
            'section_count': len(t.get('sections', [])),
            'sections': t.get('sections', []),
            'updated_at': t.get('updated_at'),
            'assets_using_this': check_type_counts.get(t.get('check_type'), 0),
        } async for t in db.service_check_templates.find({}, {"_id": 0})]
        
        return {
            'total_assets': len(assets),
            'check_type_counts': check_type_counts,
            'templates': template_info,
            'service_templates': service_templates,
            'missing_templates': missing_templates
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get diagnostics: {str(e)}")



@app.post("/api/admin/upload-assets-file")
async def upload_assets_file(file: UploadFile = File(...)):
    """Upload AssetList.xlsx: assets + Daily Check / Pre Service Sheet templates per check type"""
    try:
        parsed = parse_asset_workbook(await file.read())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to process assets file: {str(e)}")
    assets = parsed["assets"]
    if not assets:
        raise HTTPException(status_code=400, detail="No asset data found in the uploaded file")

    # Idempotent upserts - keeps ids + QR print status, retires assets missing from the file
    asset_stats = await upsert_assets(db, assets)
    if parsed["checklist_templates"]:
        await upsert_checklist_templates(db, parsed["checklist_templates"])
    if parsed["service_templates"]:
        await upsert_service_check_templates(db, parsed["service_templates"])

    return {
        "message": (
            f"Successfully uploaded {len(assets)} assets ({asset_stats['added']} added, {asset_stats['updated']} updated, "
            f"{asset_stats['retired']} retired), {len(parsed['checklist_templates'])} daily check lists "
            f"and {len(parsed['service_templates'])} pre service sheets"
        ),
        "count": len(assets),
        **asset_stats,
        "templates_created": len(parsed["checklist_templates"]),
        "service_templates_created": len(parsed["service_templates"]),
        "processed_sheets": parsed["processed_sheets"],
        "preview": assets[:5],
    }

@app.post("/api/admin/upload-checklist-file/{check_type}")
async def upload_checklist_file(check_type: str, file: UploadFile = File(...)):
    """Upload and process checklist template from Excel file"""
    try:
        import openpyxl
        from io import BytesIO
        
        # Validate check type
        valid_types = ['daily_check', 'grader_startup', 'workshop_service']
        if check_type not in valid_types:
            raise HTTPException(status_code=400, detail=f"Invalid check type. Must be one of: {valid_types}")
        
        # Read file content
        file_content = await file.read()
        
        # Load the Excel file
        workbook = openpyxl.load_workbook(BytesIO(file_content))
        sheet = workbook[workbook.sheetnames[0]]  # Use first sheet, not active
        
        # Get headers and find required columns
        headers = [str(cell.value).strip().lower() if cell.value else '' for cell in sheet[1]]
        item_col = None
        category_col = None
        critical_col = None
        
        for i, header in enumerate(headers):
            if 'item' in header or 'task' in header:
                item_col = i
            elif 'category' in header:
                category_col = i
            elif 'critical' in header or 'common' in header:
                critical_col = i
        
        if item_col is None:
            raise HTTPException(status_code=400, detail="Could not find Item or Task column in the file")
        
        # Extract checklist items
        items = []
        for row in sheet.iter_rows(min_row=2, values_only=True):  # Skip header
            if row and len(row) > item_col and row[item_col]:
                item_text = str(row[item_col]).strip()
                if item_text:
                    items.append(item_text)
        
        if not items:
            raise HTTPException(status_code=400, detail="No checklist items found in the uploaded file")
        
        # Update database (upsert - replaces just this check type's template)
        template = ChecklistTemplate(
            check_type=check_type,
            items=items
        )
        await db.checklist_templates.replace_one({"check_type": check_type}, template.dict(), upsert=True)
        
        return {
            "message": f"Successfully uploaded {len(items)} items for {check_type}",
            "count": len(items),
            "check_type": check_type,
            "preview": items[:5]
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to process checklist file: {str(e)}")

@app.post("/api/admin/dedupe-records")
async def dedupe_records():
    """One-off admin cleanup: drop duplicate staff (same employee number) / asset (same make + name) copies left by the old replace-style sync"""
    removed = {
        "staff": await dedupe_collection(db.staff, ["employee_number"]),
        "assets": await dedupe_collection(db.assets, ["make", "name"]),
    }
    return {"success": True, "removed": removed}

# OLD sync-checklists endpoint removed - now handled by sync_assets_list which processes
# checklist templates from the AssetList.xlsx file sheets

@app.get("/api/checklist-templates/{check_type:path}")
async def get_checklist_template(check_type: str):
    """Get checklist template for a specific check type"""
    try:
        template = await db.checklist_templates.find_one({"check_type": check_type}, {"_id": 0})
        if template:
            # Ensure items have compulsory flag (for backward compatibility)
            if template.get('items'):
                for i, item in enumerate(template['items']):
                    if isinstance(item, str):
                        # Convert old string format to new object format
                        template['items'][i] = {"item": item, "compulsory": False}
                    elif isinstance(item, dict) and 'compulsory' not in item:
                        item['compulsory'] = False
            return template
        else:
            # Return default templates if not found in database
            default_templates = {
                'daily_check': [
                    {"item": "Oil level check - Engine oil at correct level", "compulsory": False},
                    {"item": "Fuel level check - Adequate fuel for operation", "compulsory": False},
                    {"item": "Hydraulic fluid level - Within acceptable range", "compulsory": False},
                    {"item": "Battery condition - Terminals clean, voltage adequate", "compulsory": False},
                    {"item": "Tire/track condition - No visible damage or excessive wear", "compulsory": False},
                    {"item": "Safety guards in place - All protective covers secured", "compulsory": True},
                    {"item": "Emergency stop function - Test emergency stop button", "compulsory": True},
                    {"item": "Warning lights operational - All safety lights working", "compulsory": False},
                    {"item": "Operator seat condition - Seat belt and controls functional", "compulsory": False},
                    {"item": "Air filter condition - Clean and properly sealed", "compulsory": False},
                    {"item": "Cooling system - Radiator clear, coolant level adequate", "compulsory": False},
                    {"item": "Brake system function - Service and parking brakes operational", "compulsory": True},
                    {"item": "Steering operation - Smooth operation, no excessive play", "compulsory": False},
                    {"item": "Lights and signals - All operational lights working", "compulsory": False},
                    {"item": "Fire extinguisher - Present and within service date", "compulsory": True}
                ],
                'grader_startup': [
                    {"item": "Emergency stops working and present - Test all emergency stop buttons", "compulsory": True},
                    {"item": "Walkways clear of debris and gates closed - All access areas safe", "compulsory": True},
                    {"item": "Guards are all in place - All safety guards properly secured", "compulsory": True},
                    {"item": "All personnel accounted for and out of reach of dangers - Safety zone clear", "compulsory": True},
                    {"item": "Oil level check - Engine oil at correct level", "compulsory": False},
                    {"item": "Fuel level check - Adequate fuel for operation", "compulsory": False},
                    {"item": "Hydraulic fluid level - Within acceptable range", "compulsory": False},
                    {"item": "Battery condition - Terminals clean, voltage adequate", "compulsory": False},
                    {"item": "Track/blade condition - No visible damage or excessive wear", "compulsory": False},
                    {"item": "Blade operation - Hydraulic lift and angle functions working", "compulsory": False},
                    {"item": "Warning beacon - Rotating warning light operational", "compulsory": False},
                    {"item": "Backup alarm - Reverse warning signal functional", "compulsory": False}
                ],
                'workshop_service': []
            }
            
            items = default_templates.get(check_type, [])
            return {
                "check_type": check_type,
                "items": items,
                "source": "default"
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get checklist template: {str(e)}")

# OLD SharePoint sync endpoint removed - using new sharepoint_auto_sync with client credentials flow

EXPORT_HEADERS = ["ID", "Staff Name", "Machine Make", "Machine Model", "Check Type", "Completed At", "Status", "Satisfactory", "Unsatisfactory", "Total", "Needs Work / Repairs", "Notes", "Workshop Details", "Parts Required"]
EXPORT_PROJECTION = NO_PHOTOS_PROJECTION

def export_row(checklist: dict) -> list:
    """Flatten a checklist into one export row (shared by CSV + Excel)"""
    check_type = checklist.get('check_type', '')
    items = checklist.get('checklist_items', []) or []
    items_satisfactory = sum(1 for item in items if item.get('status') == 'satisfactory')
    items_unsatisfactory = sum(1 for item in items if item.get('status') == 'unsatisfactory')
    needs_work = [f"{item.get('item', '')}: {(item.get('notes') or '').strip() or 'no details'}" for item in items if item.get('status') == 'unsatisfactory']
    notes_list = [f"{item.get('item', '')}: {item.get('notes', '').strip()}" for item in items if (item.get('notes') or '').strip()]
    return [
        checklist.get('id', ''),
        checklist.get('staff_name', ''),
        checklist.get('machine_make', ''),
        checklist.get('machine_model', ''),
        check_type,
        str(checklist.get('completed_at', '')),
        checklist.get('status', ''),
        items_satisfactory,
        items_unsatisfactory,
        len(items),
        "; ".join(needs_work)[:5000],
        "; ".join(notes_list)[:5000],
        (checklist.get('workshop_notes') or '')[:5000],
        "; ".join(checklist.get('parts_required') or []),
    ]

def export_filename(category: Optional[str], ext: str, check_type: Optional[str] = None,
                    make: Optional[str] = None, model: Optional[str] = None, today: bool = False,
                    date_from: Optional[str] = None, date_to: Optional[str] = None) -> str:
    parts = ["all", "servicing" if category == "servicing" else "checks"]
    parts += [p for p in (check_type, make, model) if p]
    if today:
        parts.append("today")
    elif date_from or date_to:
        parts.append(f"{date_from or 'start'}_to_{date_to or 'now'}")
    return re.sub(r"[^\w.-]+", "-", "_".join(parts)) + f".{ext}"

@app.get("/api/checklists/export/csv")
async def export_checklists_csv(category: str = None, check_type: str = None, make: str = None, model: str = None, today: bool = False,
                                date_from: str = None, date_to: str = None):
    """Fast CSV export - use this for very large datasets"""
    from fastapi.responses import StreamingResponse
    import io
    import csv
    
    query = build_checklist_query(category, check_type, make, model, today, date_from, date_to)
    checklists = await db.checklists.find(query, EXPORT_PROJECTION).sort("completed_at", -1).limit(10000).to_list(length=10000)
    
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(EXPORT_HEADERS)
    for checklist in checklists:
        writer.writerow(export_row(checklist))
    
    output.seek(0)
    
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode('utf-8')),
        media_type='text/csv',
        headers={"Content-Disposition": f"attachment; filename={export_filename(category, 'csv', check_type, make, model, today, date_from, date_to)}"}
    )

@app.get("/api/checklists/export/excel")
async def export_checklists_excel(category: str = None, check_type: str = None, make: str = None, model: str = None, today: bool = False,
                                date_from: str = None, date_to: str = None):
    """Optimized Excel export for large datasets"""
    from fastapi.responses import StreamingResponse
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    
    query = build_checklist_query(category, check_type, make, model, today, date_from, date_to)
    checklists = await db.checklists.find(query, EXPORT_PROJECTION).sort("completed_at", -1).limit(10000).to_list(length=10000)
    
    if category == "servicing":
        # Service-manager workbook: Action List (repairs / parts / other issues), Parts to Order, full Service Sheets
        return StreamingResponse(
            build_servicing_workbook(checklists),
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={"Content-Disposition": f"attachment; filename={export_filename(category, 'xlsx', check_type, make, model, today, date_from, date_to)}"}
        )
    
    # Create workbook with optimized settings
    wb = Workbook(write_only=False)  # Can't use write_only with formatting
    ws = wb.active
    ws.title = "All Checks"
    
    col_widths = [38, 20, 20, 25, 18, 22, 12, 12, 14, 8, 50, 50, 50, 40]
    for i, width in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
    
    ws.append(EXPORT_HEADERS)
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
    
    for checklist in checklists:
        ws.append(export_row(checklist))
    
    # Save to BytesIO
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={"Content-Disposition": f"attachment; filename={export_filename(category, 'xlsx', check_type, make, model, today, date_from, date_to)}"}
    )

@app.get("/api/checklists/export/excel-by-machine")
async def export_checklists_excel_by_machine(make: str = None, name: str = None, model: str = None,
                                             check_type: str = None, category: str = None, today: bool = False,
                                             date_from: str = None, date_to: str = None):
    """Detailed Excel export (one sheet per check type, one column per question) - honours the same filters as /api/checklists"""
    from fastapi.responses import StreamingResponse
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    
    query = build_checklist_query(category, check_type, make, model or name, today, date_from, date_to)
    
    # Stream results in batches for memory efficiency (photos excluded - they are not exported)
    checklists = []
    cursor = db.checklists.find(query, NO_PHOTOS_PROJECTION).sort("completed_at", -1)
    async for doc in cursor:
        checklists.append(doc)
        if len(checklists) >= 10000:  # Cap at 10k for reasonable export time
            break
    
    if not checklists:
        raise HTTPException(status_code=404, detail="No checklists found")
    
    # Group by check_type
    by_type = {}
    for c in checklists:
        ct = c.get('check_type', 'unknown')
        if ct not in by_type:
            by_type[ct] = []
        by_type[ct].append(c)
    
    # Get templates (for question columns)
    templates = {}
    async for t in db.checklist_templates.find({}, {"_id": 0, "check_type": 1, "items": 1}):
        templates[t.get('check_type')] = t.get('items', [])
    
    # Create workbook
    wb = Workbook(write_only=False)  # write_only=True is faster but limited
    
    # Simple styles (apply sparingly for speed)
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    
    first_sheet = True
    
    for check_type, type_checklists in sorted(by_type.items()):
        if not type_checklists:
            continue
        
        # Create sheet
        sheet_name = check_type[:31].replace('/', '-').replace('\\', '-')
        if first_sheet:
            ws = wb.active
            ws.title = sheet_name
            first_sheet = False
        else:
            ws = wb.create_sheet(title=sheet_name)
        
        # Get all question items for this type
        all_items = []
        if check_type in templates:
            for item in templates[check_type]:
                if isinstance(item, dict):
                    all_items.append(item.get('item', ''))
                else:
                    all_items.append(str(item))
        
        # Also collect from actual data
        for c in type_checklists[:50]:  # Sample first 50 for speed
            for item in c.get('checklist_items', []):
                item_name = item.get('item', '')
                if item_name and item_name not in all_items:
                    all_items.append(item_name)
        
        # Headers
        if check_type == 'workshop_service' or not all_items:
            headers = ["Date", "Time", "Staff", "Machine Make", "Machine Model", "Notes"]
        else:
            headers = ["Date", "Time", "Staff", "Machine Make", "Machine Model"] + all_items[:50] + ["Notes"]  # Limit columns
        
        # Write header row with styling
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=header[:50])  # Truncate long headers
            cell.fill = header_fill
            cell.font = header_font
        
        # Write data rows - minimal styling for speed
        for row_idx, c in enumerate(type_checklists, 2):
            completed = c.get('completed_at', '')
            if isinstance(completed, str) and len(completed) >= 10:
                date_str = completed[:10]
                time_str = completed[11:16] if len(completed) > 16 else ''
            else:
                date_str = str(completed)[:10] if completed else ''
                time_str = ''
            
            row = [
                date_str,
                time_str,
                c.get('staff_name', ''),
                c.get('machine_make', ''),
                c.get('machine_model', '')
            ]
            
            if check_type == 'workshop_service' or not all_items:
                row.append(c.get('workshop_notes', '') or c.get('notes_summary', ''))
            else:
                # Build status map
                status_map = {}
                notes = []
                for item in c.get('checklist_items', []):
                    status_map[item.get('item', '')] = item.get('status', '')
                    if (item.get('notes') or '').strip():
                        notes.append(f"{item.get('item', '')}: {item['notes'].strip()}")
                
                # Add status for each question column
                for item_name in all_items[:50]:
                    status = status_map.get(item_name, '')
                    if status == 'satisfactory':
                        row.append('✓')
                    elif status == 'unsatisfactory':
                        row.append('✗')
                    elif status == 'n/a':
                        row.append('N/A')
                    else:
                        row.append('')
                
                row.append('; '.join(notes) if notes else c.get('notes_summary', ''))
            
            # Write row (no cell-by-cell styling for speed)
            for col, value in enumerate(row, 1):
                ws.cell(row=row_idx, column=col, value=value)
        
        # Set column widths (do this once, not per cell)
        ws.column_dimensions['A'].width = 12
        ws.column_dimensions['B'].width = 8
        ws.column_dimensions['C'].width = 15
        ws.column_dimensions['D'].width = 12
        ws.column_dimensions['E'].width = 15
        
        # Freeze first row
        ws.freeze_panes = 'A2'
    
    # Add summary sheet
    summary = wb.create_sheet(title="Summary", index=0)
    summary.append(["Check Type", "Count"])
    summary.cell(row=1, column=1).fill = header_fill
    summary.cell(row=1, column=1).font = header_font
    summary.cell(row=1, column=2).fill = header_fill
    summary.cell(row=1, column=2).font = header_font
    
    for ct, cl in sorted(by_type.items()):
        summary.append([ct, len(cl)])
    
    summary.append([])
    summary.append(["Total", len(checklists)])
    
    # Save to bytes
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={"Content-Disposition": f"attachment; filename={export_filename(category, 'xlsx', check_type, make, model or name, today).replace('all_', 'detailed_', 1)}"}
    )

# Repair Status Management Endpoints
class RepairStatusUpdate(BaseModel):
    repair_id: str
    acknowledged: Optional[bool] = None
    completed: Optional[bool] = None
    progress_notes: Optional[List[dict]] = None

@app.get("/api/repair-status/bulk")
async def get_bulk_repair_status():
    """Get status for all repairs"""
    statuses = await db.repair_status.find({}, {"_id": 0}).to_list(length=10000)  # Max 10000 statuses
    # Return as a dictionary keyed by repair_id for easy lookup
    return {status["repair_id"]: status for status in statuses}

@app.get("/api/repair-status/{repair_id}")
async def get_repair_status(repair_id: str):
    """Get status of a specific repair"""
    status = await db.repair_status.find_one({"repair_id": repair_id}, {"_id": 0})
    if not status:
        return {"repair_id": repair_id, "acknowledged": False, "completed": False, "progress_notes": []}
    return status

@app.post("/api/repair-status/acknowledge")
async def acknowledge_repair(repair_id: str):
    """Mark a repair as acknowledged"""
    await db.repair_status.update_one(
        {"repair_id": repair_id},
        {"$set": {
            "repair_id": repair_id,
            "acknowledged": True,
            "acknowledged_at": datetime.now(timezone.utc).isoformat()
        }},
        upsert=True
    )
    # Invalidate dashboard cache so counts update immediately
    await invalidate_cache()
    return {"success": True, "message": "Repair acknowledged"}

@app.post("/api/repair-status/complete")
async def complete_repair(repair_id: str, photo_count: int = 0, employee_number: str = None):
    """Mark a repair as completed. An off-road machine only goes back on the road with a
    photo of the fixed issue (v7.9)."""
    if await faults_api.repair_off_road(repair_id):
        if (photo_count or 0) < 1:
            raise HTTPException(status_code=400, detail="This machine is off the road. Take a photo of the fixed issue to put it back on the road.")
        await faults_api.mark_back_on_road(repair_id, employee_number)
    await db.repair_status.update_one(
        {"repair_id": repair_id},
        {"$set": {
            "completed": True,
            "completed_at": datetime.now(timezone.utc).isoformat()
        }},
        upsert=True
    )
    # Invalidate dashboard cache so counts update immediately
    await invalidate_cache()
    return {"success": True, "message": "Repair marked as complete"}

@app.post("/api/repair-status/add-note")
async def add_progress_note(repair_id: str, note_text: str, author: str):
    """Add a progress note to a repair"""
    note = {
        "text": note_text,
        "author": author,
        "date": datetime.now(timezone.utc).isoformat()
    }
    
    await db.repair_status.update_one(
        {"repair_id": repair_id},
        {
            "$push": {"progress_notes": note},
            "$setOnInsert": {"repair_id": repair_id, "acknowledged": False, "completed": False}
        },
        upsert=True
    )
    return {"success": True, "message": "Progress note added", "note": note}

# ============================================
# Near Miss and Suggestion Endpoints
# ============================================

@app.post("/api/near-misses")
async def create_near_miss(near_miss: NearMissCreate, employee_number: str = None):
    """Submit a new near miss report"""
    near_miss_doc = {
        "id": str(uuid.uuid4()),
        "description": near_miss.description,
        "location": near_miss.location,
        "photos": near_miss.photos,
        "is_anonymous": near_miss.is_anonymous,
        "submitted_by": near_miss.submitted_by if not near_miss.is_anonymous else None,
        "employee_number": employee_number if not near_miss.is_anonymous else None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "acknowledged": False
    }
    await db.near_misses.insert_one(near_miss_doc)
    await invalidate_cache()
    return {"success": True, "message": "Near miss reported successfully", "id": near_miss_doc["id"]}

@app.get("/api/near-misses")
async def get_near_misses(acknowledged: bool = None, limit: int = 100):
    """Get near miss reports"""
    query = {}
    if acknowledged is not None:
        query["acknowledged"] = acknowledged
    
    near_misses = await db.near_misses.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(length=limit)
    return near_misses

@app.get("/api/near-misses/count")
async def get_near_misses_count():
    """Get count of new (unacknowledged) near misses"""
    total = await db.near_misses.count_documents({})
    new_count = await db.near_misses.count_documents({"acknowledged": False})
    return {"total": total, "new": new_count}

@app.post("/api/near-misses/{near_miss_id}/acknowledge")
async def acknowledge_near_miss(near_miss_id: str, acknowledged_by: str = "Admin"):
    """Acknowledge a near miss report"""
    result = await db.near_misses.update_one(
        {"id": near_miss_id},
        {"$set": {
            "acknowledged": True,
            "acknowledged_at": datetime.now(timezone.utc).isoformat(),
            "acknowledged_by": acknowledged_by
        }}
    )
    await invalidate_cache()
    if result.modified_count > 0:
        return {"success": True, "message": "Near miss acknowledged"}
    raise HTTPException(status_code=404, detail="Near miss not found")

@app.post("/api/suggestions")
async def create_suggestion(suggestion: SuggestionCreate, employee_number: str = None):
    """Submit a new suggestion"""
    suggestion_doc = {
        "id": str(uuid.uuid4()),
        "title": suggestion.title,
        "description": suggestion.description,
        "category": suggestion.category,
        "location": suggestion.location,
        "photos": suggestion.photos,
        "is_anonymous": suggestion.is_anonymous,
        "submitted_by": suggestion.submitted_by if not suggestion.is_anonymous else None,
        "employee_number": employee_number if not suggestion.is_anonymous else None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "new"
    }
    await db.suggestions.insert_one(suggestion_doc)
    await invalidate_cache()
    return {"success": True, "message": "Suggestion submitted successfully", "id": suggestion_doc["id"]}

@app.get("/api/suggestions")
async def get_suggestions(status: str = None, limit: int = 100):
    """Get suggestions"""
    query = {}
    if status:
        query["status"] = status
    
    suggestions = await db.suggestions.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(length=limit)
    return suggestions

@app.get("/api/suggestions/count")
async def get_suggestions_count():
    """Get count of new suggestions"""
    total = await db.suggestions.count_documents({})
    new_count = await db.suggestions.count_documents({"status": "new"})
    return {"total": total, "new": new_count}

@app.put("/api/suggestions/{suggestion_id}/review")
async def review_suggestion(suggestion_id: str, status: str, reviewed_by: str = "Admin", review_notes: str = None):
    """Review a suggestion - set status to reviewed, implemented, or declined"""
    if status not in ["reviewed", "implemented", "declined"]:
        raise HTTPException(status_code=400, detail="Invalid status")
    
    result = await db.suggestions.update_one(
        {"id": suggestion_id},
        {"$set": {
            "status": status,
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "reviewed_by": reviewed_by,
            "review_notes": review_notes
        }}
    )
    await invalidate_cache()
    if result.modified_count > 0:
        return {"success": True, "message": f"Suggestion marked as {status}"}
    raise HTTPException(status_code=404, detail="Suggestion not found")

# Add comment to near miss
@app.post("/api/near-misses/{near_miss_id}/comment")
async def add_near_miss_comment(near_miss_id: str, comment: str, commented_by: str = "Admin"):
    """Add a comment to a near miss"""
    result = await db.near_misses.update_one(
        {"id": near_miss_id},
        {"$push": {"comments": {
            "text": comment,
            "by": commented_by,
            "at": datetime.now(timezone.utc).isoformat()
        }}}
    )
    if result.modified_count > 0:
        return {"success": True, "message": "Comment added"}
    raise HTTPException(status_code=404, detail="Near miss not found")

@app.put("/api/near-misses/{near_miss_id}/investigate")
async def investigate_near_miss(
    near_miss_id: str,
    severity: str = None,
    action_required: str = None,
    progress: str = None,
    investigation_notes: str = None,
    no_swp_or_not_covered: bool = False,
    swp_training_not_received: bool = False,
    trained_but_not_following: bool = False,
    investigated_by: str = None
):
    """Update investigation details for a near miss"""
    near_miss = await db.near_misses.find_one({"id": near_miss_id})
    if not near_miss:
        raise HTTPException(status_code=404, detail="Near miss not found")
    
    update_data = {
        "severity": severity,
        "action_required": action_required,
        "progress": progress,
        "investigation_notes": investigation_notes,
        "no_swp_or_not_covered": no_swp_or_not_covered,
        "swp_training_not_received": swp_training_not_received,
        "trained_but_not_following": trained_but_not_following,
        "investigated_by": investigated_by,
        "investigated_at": datetime.now(timezone.utc).isoformat()
    }
    
    await db.near_misses.update_one({"id": near_miss_id}, {"$set": update_data})
    return {"success": True, "message": "Investigation updated"}

# Add comment to suggestion
@app.post("/api/suggestions/{suggestion_id}/comment")
async def add_suggestion_comment(suggestion_id: str, comment: str, commented_by: str = "Admin"):
    """Add a comment to a suggestion"""
    result = await db.suggestions.update_one(
        {"id": suggestion_id},
        {"$push": {"comments": {
            "text": comment,
            "by": commented_by,
            "at": datetime.now(timezone.utc).isoformat()
        }}}
    )
    if result.modified_count > 0:
        return {"success": True, "message": "Comment added"}
    raise HTTPException(status_code=404, detail="Suggestion not found")

# Near miss stats by location for pie chart
@app.get("/api/near-misses/stats/by-location")
async def get_near_misses_by_location():
    """Get near misses grouped by location for the last 4 months"""
    four_months_ago = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    
    pipeline = [
        {"$match": {"created_at": {"$gte": four_months_ago}}},
        {"$group": {
            "_id": {"$ifNull": ["$location", "Unknown"]},
            "count": {"$sum": 1}
        }},
        {"$project": {
            "location": "$_id",
            "count": 1,
            "_id": 0
        }}
    ]
    
    results = await db.near_misses.aggregate(pipeline).to_list(length=100)
    return results

# ============================================
# Accident Endpoints (Matching official accident record book)
# ============================================

@app.post("/api/accidents")
async def create_accident(accident: AccidentCreate, employee_number: str = None):
    """Report a new accident - matching official accident record book format"""
    # Generate report number
    count = await db.accidents.count_documents({})
    report_number = f"AR-{count + 1:04d}"
    
    accident_doc = {
        "id": str(uuid.uuid4()),
        "report_number": report_number,
        
        # Section 1: About the person who had the accident
        "injured_name": accident.injured_name,
        "injured_address": accident.injured_address,
        "injured_postcode": accident.injured_postcode,
        "injured_occupation": accident.injured_occupation,
        
        # Section 2: About you, the person filling in this record
        "reporter_name": accident.reporter_name,
        "reporter_address": accident.reporter_address,
        "reporter_postcode": accident.reporter_postcode,
        "reporter_occupation": accident.reporter_occupation,
        
        # Section 3: About the accident
        "accident_date": accident.accident_date,
        "accident_time": accident.accident_time,
        "accident_location": accident.accident_location,
        "accident_description": accident.accident_description,
        "injury_details": accident.injury_details,
        
        # Section 4: Employee consent
        "employee_consent": accident.employee_consent,
        
        # Section 5: RIDDOR (to be filled by employer)
        "riddor_reportable": False,
        "riddor_how_reported": None,
        "riddor_date_reported": None,
        
        # Additional
        "photos": accident.photos,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "new",
        "comments": []
    }
    await db.accidents.insert_one(accident_doc)
    await invalidate_cache()
    return {"success": True, "message": "Accident reported successfully", "id": accident_doc["id"], "report_number": report_number}

@app.get("/api/accidents")
async def get_accidents(status: str = None, limit: int = 100):
    """Get accident reports"""
    query = {}
    if status:
        query["status"] = status
    
    accidents = await db.accidents.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(length=limit)
    return accidents

@app.get("/api/accidents/count")
async def get_accidents_count():
    """Get count of accidents"""
    total = await db.accidents.count_documents({})
    new_count = await db.accidents.count_documents({"status": "new"})
    return {"total": total, "new": new_count}

@app.put("/api/accidents/{accident_id}/investigate")
async def investigate_accident(accident_id: str, status: str, investigated_by: str = "Admin", investigation_notes: str = None):
    """Update accident investigation status"""
    if status not in ["investigating", "closed"]:
        raise HTTPException(status_code=400, detail="Invalid status")
    
    result = await db.accidents.update_one(
        {"id": accident_id},
        {"$set": {
            "status": status,
            "investigated_at": datetime.now(timezone.utc).isoformat(),
            "investigated_by": investigated_by,
            "investigation_notes": investigation_notes
        }}
    )
    await invalidate_cache()
    if result.modified_count > 0:
        return {"success": True, "message": f"Accident marked as {status}"}
    raise HTTPException(status_code=404, detail="Accident not found")

@app.put("/api/accidents/{accident_id}/riddor")
async def update_riddor(accident_id: str, riddor_reportable: bool, how_reported: str = None, date_reported: str = None):
    """Update RIDDOR reporting details (employer only)"""
    result = await db.accidents.update_one(
        {"id": accident_id},
        {"$set": {
            "riddor_reportable": riddor_reportable,
            "riddor_how_reported": how_reported,
            "riddor_date_reported": date_reported
        }}
    )
    if result.modified_count > 0:
        return {"success": True, "message": "RIDDOR details updated"}
    raise HTTPException(status_code=404, detail="Accident not found")

@app.post("/api/accidents/{accident_id}/comment")
async def add_accident_comment(accident_id: str, comment: str, commented_by: str = "Admin"):
    """Add a comment to an accident"""
    result = await db.accidents.update_one(
        {"id": accident_id},
        {"$push": {"comments": {
            "text": comment,
            "by": commented_by,
            "at": datetime.now(timezone.utc).isoformat()
        }}}
    )
    if result.modified_count > 0:
        return {"success": True, "message": "Comment added"}
    raise HTTPException(status_code=404, detail="Accident not found")

# ============================================
# Whistleblowing Endpoints
# ============================================

@app.post("/api/whistleblowing")
async def create_whistleblow(whistleblow: WhistleblowCreate, employee_number: str = None):
    """Submit a whistleblowing report"""
    whistleblow_doc = {
        "id": str(uuid.uuid4()),
        "title": whistleblow.title,
        "description": whistleblow.description,
        "category": whistleblow.category,
        "location": whistleblow.location,
        "is_anonymous": whistleblow.is_anonymous,
        "submitted_by": whistleblow.submitted_by if not whistleblow.is_anonymous else None,
        "employee_number": employee_number if not whistleblow.is_anonymous else None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "new",
        "comments": []
    }
    await db.whistleblowing.insert_one(whistleblow_doc)
    await invalidate_cache()
    return {"success": True, "message": "Report submitted successfully", "id": whistleblow_doc["id"]}

@app.get("/api/whistleblowing")
async def get_whistleblowing(status: str = None, limit: int = 100):
    """Get whistleblowing reports"""
    query = {}
    if status:
        query["status"] = status
    
    reports = await db.whistleblowing.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(length=limit)
    return reports

@app.get("/api/whistleblowing/count")
async def get_whistleblowing_count():
    """Get count of whistleblowing reports"""
    total = await db.whistleblowing.count_documents({})
    new_count = await db.whistleblowing.count_documents({"status": "new"})
    return {"total": total, "new": new_count}

@app.put("/api/whistleblowing/{report_id}/investigate")
async def investigate_whistleblow(report_id: str, status: str, investigated_by: str = "Admin", investigation_notes: str = None):
    """Update whistleblowing investigation status"""
    if status not in ["investigating", "resolved", "dismissed"]:
        raise HTTPException(status_code=400, detail="Invalid status")
    
    result = await db.whistleblowing.update_one(
        {"id": report_id},
        {"$set": {
            "status": status,
            "investigated_at": datetime.now(timezone.utc).isoformat(),
            "investigated_by": investigated_by,
            "investigation_notes": investigation_notes
        }}
    )
    await invalidate_cache()
    if result.modified_count > 0:
        return {"success": True, "message": f"Report marked as {status}"}
    raise HTTPException(status_code=404, detail="Report not found")

@app.post("/api/whistleblowing/{report_id}/comment")
async def add_whistleblow_comment(report_id: str, comment: str, commented_by: str = "Admin"):
    """Add a comment to a whistleblowing report"""
    result = await db.whistleblowing.update_one(
        {"id": report_id},
        {"$push": {"comments": {
            "text": comment,
            "by": commented_by,
            "at": datetime.now(timezone.utc).isoformat()
        }}}
    )
    if result.modified_count > 0:
        return {"success": True, "message": "Comment added"}
    raise HTTPException(status_code=404, detail="Report not found")

# ============================================
# Training Records Endpoints
# ============================================

@app.post("/api/training")
async def create_training_record(training: TrainingRecordCreate):
    """Create a new training record"""
    trainees_with_signatures = []
    for trainee in training.trainees:
        trainees_with_signatures.append({
            "employee_id": trainee.get("employee_id"),
            "employee_name": trainee.get("employee_name"),
            "is_agency": trainee.get("is_agency", False),
            "signed": False,
            "signed_at": None,
            "signature_data": None
        })
    
    training_doc = {
        "id": str(uuid.uuid4()),
        "swp_number": training.swp_number,
        "swp_version": training.swp_version,
        "department": training.department,
        "training_date": training.training_date,
        "notes": training.notes,
        "trainer_name": training.trainer_name,
        "trainer_employee_number": training.trainer_employee_number,
        "trainees": trainees_with_signatures,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "pending_signatures"
    }
    
    await db.training_records.insert_one(training_doc)
    return {"success": True, "message": "Training record created", "id": training_doc["id"]}

@app.get("/api/training")
async def get_training_records(status: str = None, limit: int = 100):
    """Get all training records"""
    query = {}
    if status:
        query["status"] = status
    records = await db.training_records.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(length=limit)
    return records

@app.get("/api/training/{record_id}")
async def get_training_record(record_id: str):
    """Get a specific training record"""
    record = await db.training_records.find_one({"id": record_id}, {"_id": 0})
    if not record:
        raise HTTPException(status_code=404, detail="Training record not found")
    return record

@app.get("/api/training/pending/{employee_number}")
async def get_pending_signatures(employee_number: str):
    """Get training records pending signature for a specific employee"""
    # Find records where this employee hasn't signed yet
    records = await db.training_records.find({
        "trainees": {
            "$elemMatch": {
                "employee_id": employee_number,
                "signed": False
            }
        }
    }, {"_id": 0}).to_list(length=100)
    return records

@app.put("/api/training/{record_id}/sign")
async def sign_training_record(record_id: str, employee_id: str = None, employee_name: str = None, signature_data: str = None):
    """Sign a training record"""
    record = await db.training_records.find_one({"id": record_id})
    if not record:
        raise HTTPException(status_code=404, detail="Training record not found")
    
    # Find and update the trainee's signature
    trainees = record.get("trainees", [])
    updated = False
    all_signed = True
    
    for trainee in trainees:
        # Match by employee_id or employee_name for agency staff
        if (employee_id and trainee.get("employee_id") == employee_id) or \
           (employee_name and trainee.get("employee_name") == employee_name and trainee.get("is_agency")):
            trainee["signed"] = True
            trainee["signed_at"] = datetime.now(timezone.utc).isoformat()
            trainee["signature_data"] = signature_data
            updated = True
        
        if not trainee.get("signed"):
            all_signed = False
    
    if not updated:
        raise HTTPException(status_code=404, detail="Trainee not found in this record")
    
    # Update the record
    new_status = "completed" if all_signed else "pending_signatures"
    await db.training_records.update_one(
        {"id": record_id},
        {"$set": {"trainees": trainees, "status": new_status}}
    )
    
    return {"success": True, "message": "Signature recorded", "all_signed": all_signed}

@app.delete("/api/training/{record_id}")
async def delete_training_record(record_id: str):
    """Delete a training record"""
    result = await db.training_records.delete_one({"id": record_id})
    if result.deleted_count > 0:
        return {"success": True, "message": "Training record deleted"}
    raise HTTPException(status_code=404, detail="Training record not found")

@app.put("/api/training/{record_id}/sage-hr")
async def update_sage_hr_status(record_id: str, added: bool = True, updated_by: str = None):
    """Update the Sage HR status for a training record"""
    record = await db.training_records.find_one({"id": record_id})
    if not record:
        raise HTTPException(status_code=404, detail="Training record not found")
    
    update_data = {
        "added_to_sage_hr": added,
        "added_to_sage_hr_at": datetime.now(timezone.utc).isoformat() if added else None,
        "added_to_sage_hr_by": updated_by if added else None
    }
    
    await db.training_records.update_one({"id": record_id}, {"$set": update_data})
    return {"success": True, "message": "Sage HR status updated"}

@app.get("/api/training/stats/count")
async def get_training_stats():
    """Get training record counts"""
    total = await db.training_records.count_documents({})
    pending = await db.training_records.count_documents({"status": "pending_signatures"})
    completed = await db.training_records.count_documents({"status": "completed"})
    return {"total": total, "pending": pending, "completed": completed}

# ============================================
# Work Progress Tracking Endpoints
# ============================================

@app.get("/api/jobs")
async def get_all_jobs():
    """Get all jobs with calculated stats for dashboard"""
    jobs = await db.jobs.find({}, {"_id": 0}).to_list(length=1000)
    
    result = []
    for job in jobs:
        # Get all work entries for this job
        entries = await db.work_entries.find(
            {"job_id": job["id"]}, 
            {"_id": 0}
        ).sort("date_completed", 1).to_list(length=10000)
        
        # Calculate total completed
        total_completed = sum(e.get("hectares_completed", 0) for e in entries)
        area_left = max(0, job.get("total_area", 0) - total_completed)
        
        # Calculate Ha/day (average of daily entries)
        ha_per_day = 0
        if entries:
            # Group entries by date and calculate daily totals
            daily_totals = {}
            for entry in entries:
                date = entry.get("date_completed", "")[:10]  # Get just the date part
                if date:
                    daily_totals[date] = daily_totals.get(date, 0) + entry.get("hectares_completed", 0)
            
            if daily_totals:
                ha_per_day = sum(daily_totals.values()) / len(daily_totals)
        
        # Auto-update status to complete if area_left is 0
        if area_left <= 0 and job.get("status") == "active":
            await db.jobs.update_one(
                {"id": job["id"]},
                {"$set": {"status": "complete"}}
            )
            job["status"] = "complete"
        
        result.append({
            **job,
            "total_completed": round(total_completed, 2),
            "area_left": round(area_left, 2),
            "ha_per_day": round(ha_per_day, 2),
            "entries_count": len(entries),
            "last_entry": entries[-1] if entries else None
        })
    
    # Sort: active jobs first, then by name
    result.sort(key=lambda x: (0 if x["status"] == "active" else 1, x["name"]))
    
    return result

@app.post("/api/admin/jobs")
async def create_job(job_data: JobCreate):
    """Create a new job"""
    job = Job(
        name=job_data.name,
        total_area=job_data.total_area,
        target_date=job_data.target_date
    )
    
    await db.jobs.insert_one(job.dict())
    
    return {
        "success": True,
        "message": f"Job '{job.name}' created successfully",
        "job": job.dict()
    }

@app.get("/api/admin/jobs/{job_id}")
async def get_job_details(job_id: str):
    """Get detailed job info including all work entries"""
    job = await db.jobs.find_one({"id": job_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    entries = await db.work_entries.find(
        {"job_id": job_id}, 
        {"_id": 0}
    ).sort("date_completed", -1).to_list(length=10000)
    
    total_completed = sum(e.get("hectares_completed", 0) for e in entries)
    
    return {
        **job,
        "total_completed": round(total_completed, 2),
        "area_left": round(max(0, job.get("total_area", 0) - total_completed), 2),
        "entries": entries
    }

@app.post("/api/admin/jobs/{job_id}/work-entry")
async def add_work_entry(job_id: str, entry_data: WorkEntryCreate):
    """Add a work entry to a job"""
    # Verify job exists
    job = await db.jobs.find_one({"id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Use provided date or today
    date_completed = entry_data.date_completed or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    
    entry = WorkEntry(
        job_id=job_id,
        hectares_completed=entry_data.hectares_completed,
        date_completed=date_completed,
        entered_by=entry_data.entered_by
    )
    
    await db.work_entries.insert_one(entry.dict())
    
    # Check if job should be marked complete
    entries = await db.work_entries.find({"job_id": job_id}, {"_id": 0}).to_list(length=10000)
    total_completed = sum(e.get("hectares_completed", 0) for e in entries)
    area_left = max(0, job.get("total_area", 0) - total_completed)
    
    if area_left <= 0:
        await db.jobs.update_one({"id": job_id}, {"$set": {"status": "complete"}})
    
    return {
        "success": True,
        "message": f"Added {entry_data.hectares_completed} Ha to '{job['name']}'",
        "entry": entry.dict(),
        "total_completed": round(total_completed, 2),
        "area_left": round(area_left, 2)
    }

@app.delete("/api/admin/jobs/{job_id}")
async def delete_job(job_id: str):
    """Delete a job and all its work entries"""
    job = await db.jobs.find_one({"id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Delete job and all related entries
    await db.jobs.delete_one({"id": job_id})
    deleted_entries = await db.work_entries.delete_many({"job_id": job_id})
    
    return {
        "success": True,
        "message": f"Job '{job['name']}' deleted",
        "entries_deleted": deleted_entries.deleted_count
    }

@app.put("/api/admin/jobs/{job_id}")
async def update_job(job_id: str, job_data: JobCreate):
    """Update a job's name, total area, or target date"""
    job = await db.jobs.find_one({"id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    await db.jobs.update_one(
        {"id": job_id},
        {"$set": {"name": job_data.name, "total_area": job_data.total_area, "target_date": job_data.target_date}}
    )
    
    return {
        "success": True,
        "message": f"Job updated successfully"
    }

@app.put("/api/admin/jobs/{job_id}/reopen")
async def reopen_job(job_id: str):
    """Reopen a completed job (set status back to active)"""
    job = await db.jobs.find_one({"id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    await db.jobs.update_one({"id": job_id}, {"$set": {"status": "active"}})
    
    return {
        "success": True,
        "message": f"Job '{job['name']}' reopened"
    }

@app.delete("/api/admin/work-entries/{entry_id}")
async def delete_work_entry(entry_id: str):
    """Delete a specific work entry"""
    entry = await db.work_entries.find_one({"id": entry_id})
    if not entry:
        raise HTTPException(status_code=404, detail="Work entry not found")
    
    await db.work_entries.delete_one({"id": entry_id})
    
    # Check if parent job should be reopened
    job = await db.jobs.find_one({"id": entry["job_id"]})
    if job and job.get("status") == "complete":
        entries = await db.work_entries.find({"job_id": job["id"]}, {"_id": 0}).to_list(length=10000)
        total_completed = sum(e.get("hectares_completed", 0) for e in entries)
        if total_completed < job.get("total_area", 0):
            await db.jobs.update_one({"id": job["id"]}, {"$set": {"status": "active"}})
    
    return {
        "success": True,
        "message": "Work entry deleted"
    }

# ============ EXCEL EXPORT ENDPOINTS FOR NEW FEATURES ============

@app.get("/api/near-misses/export/excel")
async def export_near_misses_excel():
    """Export all near misses to Excel"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    
    near_misses = await db.near_misses.find({}, {"_id": 0}).to_list(length=10000)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Near Misses"
    
    # Headers
    headers = ["ID", "Date", "Location", "Description", "Submitted By", "Anonymous", "Acknowledged", "Acknowledged By", "Acknowledged Date"]
    header_fill = PatternFill(start_color="FF6B6B", end_color="FF6B6B", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    
    # Data
    for row_num, nm in enumerate(near_misses, 2):
        ws.cell(row=row_num, column=1, value=nm.get("id", ""))
        ws.cell(row=row_num, column=2, value=nm.get("created_at", "")[:10] if nm.get("created_at") else "")
        ws.cell(row=row_num, column=3, value=nm.get("location", ""))
        ws.cell(row=row_num, column=4, value=nm.get("description", ""))
        ws.cell(row=row_num, column=5, value=nm.get("submitted_by", "") if not nm.get("is_anonymous") else "Anonymous")
        ws.cell(row=row_num, column=6, value="Yes" if nm.get("is_anonymous") else "No")
        ws.cell(row=row_num, column=7, value="Yes" if nm.get("acknowledged") else "No")
        ws.cell(row=row_num, column=8, value=nm.get("acknowledged_by", ""))
        ws.cell(row=row_num, column=9, value=nm.get("acknowledged_at", "")[:10] if nm.get("acknowledged_at") else "")
    
    # Adjust column widths
    ws.column_dimensions['A'].width = 40
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 20
    ws.column_dimensions['D'].width = 50
    ws.column_dimensions['E'].width = 20
    ws.column_dimensions['F'].width = 12
    ws.column_dimensions['G'].width = 14
    ws.column_dimensions['H'].width = 20
    ws.column_dimensions['I'].width = 18
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={"Content-Disposition": "attachment; filename=near_misses.xlsx"}
    )

@app.get("/api/suggestions/export/excel")
async def export_suggestions_excel():
    """Export all suggestions to Excel"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    
    suggestions = await db.suggestions.find({}, {"_id": 0}).to_list(length=10000)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Suggestions"
    
    # Headers
    headers = ["ID", "Date", "Title", "Category", "Location", "Description", "Submitted By", "Anonymous", "Status", "Reviewed By", "Review Notes"]
    header_fill = PatternFill(start_color="4ECDC4", end_color="4ECDC4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    
    # Data
    for row_num, sg in enumerate(suggestions, 2):
        ws.cell(row=row_num, column=1, value=sg.get("id", ""))
        ws.cell(row=row_num, column=2, value=sg.get("created_at", "")[:10] if sg.get("created_at") else "")
        ws.cell(row=row_num, column=3, value=sg.get("title", ""))
        ws.cell(row=row_num, column=4, value=sg.get("category", ""))
        ws.cell(row=row_num, column=5, value=sg.get("location", ""))
        ws.cell(row=row_num, column=6, value=sg.get("description", ""))
        ws.cell(row=row_num, column=7, value=sg.get("submitted_by", "") if not sg.get("is_anonymous") else "Anonymous")
        ws.cell(row=row_num, column=8, value="Yes" if sg.get("is_anonymous") else "No")
        ws.cell(row=row_num, column=9, value=sg.get("status", "new").capitalize())
        ws.cell(row=row_num, column=10, value=sg.get("reviewed_by", ""))
        ws.cell(row=row_num, column=11, value=sg.get("review_notes", ""))
    
    # Adjust column widths
    ws.column_dimensions['A'].width = 40
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 25
    ws.column_dimensions['D'].width = 18
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 50
    ws.column_dimensions['G'].width = 20
    ws.column_dimensions['H'].width = 12
    ws.column_dimensions['I'].width = 14
    ws.column_dimensions['J'].width = 20
    ws.column_dimensions['K'].width = 40
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={"Content-Disposition": "attachment; filename=suggestions.xlsx"}
    )

@app.get("/api/accidents/export/excel")
async def export_accidents_excel():
    """Export all accidents to Excel"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    
    accidents = await db.accidents.find({}, {"_id": 0}).to_list(length=10000)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Accidents"
    
    # Headers
    headers = [
        "Report No", "Date", "Time", "Location", 
        "Injured Name", "Injured Occupation", "Injured Address",
        "Reporter Name", "Reporter Occupation",
        "Accident Description", "Injury Details",
        "Employee Consent", "RIDDOR Reportable", "RIDDOR How Reported", "RIDDOR Date Reported",
        "Status", "Investigation Notes", "Investigated By"
    ]
    header_fill = PatternFill(start_color="9B59B6", end_color="9B59B6", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    
    # Data
    for row_num, acc in enumerate(accidents, 2):
        ws.cell(row=row_num, column=1, value=acc.get("report_number", ""))
        ws.cell(row=row_num, column=2, value=acc.get("accident_date", ""))
        ws.cell(row=row_num, column=3, value=acc.get("accident_time", ""))
        ws.cell(row=row_num, column=4, value=acc.get("accident_location", ""))
        ws.cell(row=row_num, column=5, value=acc.get("injured_name", ""))
        ws.cell(row=row_num, column=6, value=acc.get("injured_occupation", ""))
        ws.cell(row=row_num, column=7, value=f"{acc.get('injured_address', '')} {acc.get('injured_postcode', '')}".strip())
        ws.cell(row=row_num, column=8, value=acc.get("reporter_name", ""))
        ws.cell(row=row_num, column=9, value=acc.get("reporter_occupation", ""))
        ws.cell(row=row_num, column=10, value=acc.get("accident_description", ""))
        ws.cell(row=row_num, column=11, value=acc.get("injury_details", ""))
        ws.cell(row=row_num, column=12, value="Yes" if acc.get("employee_consent") else "No")
        ws.cell(row=row_num, column=13, value="Yes" if acc.get("riddor_reportable") else "No")
        ws.cell(row=row_num, column=14, value=acc.get("riddor_how_reported", ""))
        ws.cell(row=row_num, column=15, value=acc.get("riddor_date_reported", ""))
        ws.cell(row=row_num, column=16, value=acc.get("status", "new").capitalize())
        ws.cell(row=row_num, column=17, value=acc.get("investigation_notes", ""))
        ws.cell(row=row_num, column=18, value=acc.get("investigated_by", ""))
    
    # Adjust column widths
    ws.column_dimensions['A'].width = 12
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 10
    ws.column_dimensions['D'].width = 25
    ws.column_dimensions['E'].width = 20
    ws.column_dimensions['F'].width = 18
    ws.column_dimensions['G'].width = 35
    ws.column_dimensions['H'].width = 20
    ws.column_dimensions['I'].width = 18
    ws.column_dimensions['J'].width = 50
    ws.column_dimensions['K'].width = 35
    ws.column_dimensions['L'].width = 16
    ws.column_dimensions['M'].width = 16
    ws.column_dimensions['N'].width = 20
    ws.column_dimensions['O'].width = 18
    ws.column_dimensions['P'].width = 14
    ws.column_dimensions['Q'].width = 40
    ws.column_dimensions['R'].width = 20
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={"Content-Disposition": "attachment; filename=accidents.xlsx"}
    )

@app.get("/api/whistleblowing/export/excel")
async def export_whistleblowing_excel():
    """Export all whistleblowing reports to Excel"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    
    reports = await db.whistleblowing.find({}, {"_id": 0}).to_list(length=10000)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Whistleblowing"
    
    # Headers
    headers = ["ID", "Date", "Title", "Category", "Location", "Description", "Submitted By", "Anonymous", "Status", "Investigation Notes", "Investigated By"]
    header_fill = PatternFill(start_color="F39C12", end_color="F39C12", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    
    # Data
    for row_num, rp in enumerate(reports, 2):
        ws.cell(row=row_num, column=1, value=rp.get("id", ""))
        ws.cell(row=row_num, column=2, value=rp.get("created_at", "")[:10] if rp.get("created_at") else "")
        ws.cell(row=row_num, column=3, value=rp.get("title", ""))
        ws.cell(row=row_num, column=4, value=rp.get("category", ""))
        ws.cell(row=row_num, column=5, value=rp.get("location", ""))
        ws.cell(row=row_num, column=6, value=rp.get("description", ""))
        ws.cell(row=row_num, column=7, value=rp.get("submitted_by", "") if not rp.get("is_anonymous") else "Anonymous")
        ws.cell(row=row_num, column=8, value="Yes" if rp.get("is_anonymous") else "No")
        ws.cell(row=row_num, column=9, value=rp.get("status", "new").capitalize())
        ws.cell(row=row_num, column=10, value=rp.get("investigation_notes", ""))
        ws.cell(row=row_num, column=11, value=rp.get("investigated_by", ""))
    
    # Adjust column widths
    ws.column_dimensions['A'].width = 40
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 30
    ws.column_dimensions['D'].width = 18
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 50
    ws.column_dimensions['G'].width = 20
    ws.column_dimensions['H'].width = 12
    ws.column_dimensions['I'].width = 14
    ws.column_dimensions['J'].width = 40
    ws.column_dimensions['K'].width = 20
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    
    return StreamingResponse(
        output,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={"Content-Disposition": "attachment; filename=whistleblowing.xlsx"}
    )

# DAILY WORKPLAN ENDPOINTS
# Collections:
#   db.workplan        -> single doc {key:'current', week_start, draft_rows, published_rows, published_week_start, published_at}
#   db.workplan_jobs   -> {id, name, order}
#   db.workplan_colors -> {id, name, color, order}
# ==========================================================================

class WorkplanSaveRequest(BaseModel):
    week_start: str
    rows: List[dict] = []

class JobItem(BaseModel):
    name: str

class ColorItem(BaseModel):
    name: str
    color: str

@app.get("/api/workplan")
async def get_workplan():
    """Return the draft workplan that managers edit."""
    doc = await db.workplan.find_one({"key": "current"}, {"_id": 0})
    if not doc:
        return {"week_start": None, "rows": [], "published_at": None, "is_published": False}
    return {
        "week_start": doc.get("week_start"),
        "rows": doc.get("draft_rows", []),
        "published_at": doc.get("published_at"),
        "is_published": bool(doc.get("published_rows"))
    }

@app.put("/api/workplan")
async def save_workplan(req: WorkplanSaveRequest):
    """Save the draft workplan. Auto-archives previous week if week_start changed."""
    # Check if week changed — archive the old one
    existing = await db.workplan.find_one({"key": "current"}, {"_id": 0})
    if existing and existing.get("week_start") and existing.get("week_start") != req.week_start:
        old_rows = existing.get("draft_rows", [])
        if old_rows:
            await db.workplan_archive.update_one(
                {"week_start": existing["week_start"]},
                {"$set": {
                    "week_start": existing["week_start"],
                    "rows": old_rows,
                    "archived_at": datetime.now(timezone.utc).isoformat()
                }},
                upsert=True
            )
    await db.workplan.update_one(
        {"key": "current"},
        {"$set": {
            "key": "current",
            "week_start": req.week_start,
            "draft_rows": req.rows,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }},
        upsert=True
    )
    return {"success": True}

@app.post("/api/workplan/publish")
async def publish_workplan():
    """Publish the current draft so staff see it on the dashboard."""
    doc = await db.workplan.find_one({"key": "current"})
    if not doc:
        raise HTTPException(status_code=404, detail="No workplan to publish")
    now = datetime.now(timezone.utc).isoformat()
    await db.workplan.update_one(
        {"key": "current"},
        {"$set": {
            "published_rows": doc.get("draft_rows", []),
            "published_week_start": doc.get("week_start"),
            "published_at": now
        }}
    )
    return {"success": True, "published_at": now}

# Workplan presence tracking - in-memory for simplicity (resets on server restart)
workplan_active_users = {}  # {user_id: {name: str, last_seen: datetime}}
PRESENCE_TIMEOUT_SECONDS = 60  # Consider user gone after 60 seconds

class PresenceRequest(BaseModel):
    user_id: str
    user_name: str

@app.post("/api/workplan/presence/heartbeat")
async def workplan_presence_heartbeat(req: PresenceRequest):
    """Update user's presence in the workplan editor."""
    now = datetime.now(timezone.utc)
    workplan_active_users[req.user_id] = {
        "name": req.user_name,
        "last_seen": now
    }
    
    # Clean up stale users
    stale_cutoff = now - timedelta(seconds=PRESENCE_TIMEOUT_SECONDS)
    stale_users = [uid for uid, data in workplan_active_users.items() 
                   if data["last_seen"] < stale_cutoff]
    for uid in stale_users:
        del workplan_active_users[uid]
    
    # Return list of other active users
    other_users = [
        {"user_id": uid, "name": data["name"]}
        for uid, data in workplan_active_users.items()
        if uid != req.user_id
    ]
    
    return {"active_users": other_users}

@app.post("/api/workplan/presence/leave")
async def workplan_presence_leave(req: PresenceRequest):
    """Remove user from active users when they leave the page."""
    if req.user_id in workplan_active_users:
        del workplan_active_users[req.user_id]
    return {"success": True}

@app.get("/api/workplan/published")
async def get_published_workplan():
    """Return the published workplan for the staff dashboard view — this week
    and, when the spreadsheet had it, next week as well."""
    doc = await db.workplan.find_one({"key": "current"}, {"_id": 0})
    if not doc or not doc.get("published_rows"):
        return {"week_start": None, "rows": [], "published_at": None,
                "next_week_start": None, "next_rows": []}
    return {
        "week_start": doc.get("published_week_start"),
        "rows": doc.get("published_rows", []),
        "published_at": doc.get("published_at"),
        "next_week_start": doc.get("next_week_start"),
        "next_rows": doc.get("next_published_rows", []) or [],
    }

@app.get("/api/workplan/jobs")
async def get_workplan_jobs():
    jobs = await db.workplan_jobs.find({}, {"_id": 0}).sort("order", 1).to_list(length=None)
    return jobs

@app.post("/api/workplan/jobs")
async def add_workplan_job(item: JobItem):
    if not item.name.strip():
        raise HTTPException(status_code=400, detail="Job name is required")
    count = await db.workplan_jobs.count_documents({})
    job = {"id": str(uuid.uuid4()), "name": item.name.strip(), "order": count}
    await db.workplan_jobs.insert_one({**job})
    return job

@app.delete("/api/workplan/jobs/{job_id}")
async def delete_workplan_job(job_id: str):
    await db.workplan_jobs.delete_one({"id": job_id})
    return {"success": True}

@app.get("/api/workplan/colors")
async def get_workplan_colors():
    colors = await db.workplan_colors.find({}, {"_id": 0}).sort("order", 1).to_list(length=None)
    return colors

@app.post("/api/workplan/colors")
async def add_workplan_color(item: ColorItem):
    if not item.name.strip():
        raise HTTPException(status_code=400, detail="Colour name is required")
    count = await db.workplan_colors.count_documents({})
    c = {"id": str(uuid.uuid4()), "name": item.name.strip(), "color": item.color, "order": count}
    await db.workplan_colors.insert_one({**c})
    return c

@app.put("/api/workplan/colors/{color_id}")
async def update_workplan_color(color_id: str, item: ColorItem):
    await db.workplan_colors.update_one(
        {"id": color_id},
        {"$set": {"name": item.name.strip(), "color": item.color}}
    )
    return {"success": True}

@app.delete("/api/workplan/colors/{color_id}")
async def delete_workplan_color(color_id: str):
    await db.workplan_colors.delete_one({"id": color_id})
    return {"success": True}

@app.post("/api/admin/workplan/import-staff")
async def import_workplan_staff():
    """Import staff rows from the uploaded original Excel workplan into the current week's workplan.
    Parses daily assignments, marks leavers, fuzzy-matches job names."""
    import openpyxl, re
    from io import BytesIO
    from difflib import get_close_matches
    
    excel_url = "https://customer-assets.emergentagent.com/job_3e1cee5c-63e2-4d27-9a1e-16878b2e56b8/artifacts/ls1wpmcs_Daily%2520Workplan%25202024%20%28version%201%29.xlsb.xlsx"
    
    import httpx
    async with httpx.AsyncClient() as client:
        resp = await client.get(excel_url)
        if resp.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to download Excel file")
        wb = openpyxl.load_workbook(BytesIO(resp.content), data_only=True)
    
    # Build job name lookup for fuzzy matching
    all_jobs_docs = await db.workplan_jobs.find({}, {"_id": 0}).to_list(length=None)
    job_names = [j["name"] for j in all_jobs_docs]
    job_names_lower = {j.lower().strip(): j for j in job_names}
    
    # Get colour categories for auto-assignment
    all_colors = await db.workplan_colors.find({}, {"_id": 0}).to_list(length=None)
    color_by_name = {c["name"].lower(): c for c in all_colors}
    
    def fuzzy_match_job(raw):
        if not raw:
            return ''
        raw_clean = raw.strip()
        if not raw_clean:
            return ''
        # Exact match (case-insensitive)
        if raw_clean.lower() in job_names_lower:
            return job_names_lower[raw_clean.lower()]
        # Close match
        matches = get_close_matches(raw_clean.lower(), list(job_names_lower.keys()), n=1, cutoff=0.6)
        if matches:
            return job_names_lower[matches[0]]
        # Partial match
        for jn_lower, jn in job_names_lower.items():
            if raw_clean.lower() in jn_lower or jn_lower in raw_clean.lower():
                return jn
        return raw_clean  # Return as-is if no match
    
    def auto_color_for_notes(notes_text):
        """Try to assign a colour based on field/notes text."""
        if not notes_text:
            return '', ''
        nl = notes_text.lower()
        for cname, cdata in color_by_name.items():
            # Check if crop/area name appears in notes
            if cname.replace('/', '').replace(' ', '') in nl.replace('/', '').replace(' ', ''):
                return cdata.get('color', ''), cdata.get('id', '')
        # Common keywords
        if 'larkshall' in nl:
            c = color_by_name.get('larkshall')
            if c: return c['color'], c['id']
        if 'snetterton' in nl:
            c = color_by_name.get('snetterton')
            if c: return c['color'], c['id']
        if 'onion' in nl:
            c = color_by_name.get('onions')
            if c: return c['color'], c['id']
        if 'carrot' in nl:
            c = color_by_name.get('carrots')
            if c: return c['color'], c['id']
        if 'potato' in nl or 'spud' in nl:
            c = color_by_name.get('potatoes')
            if c: return c['color'], c['id']
        return '', ''
    
    rows = []
    jcb_reached = False
    
    # Parse Main Sheet
    ws_main = wb['Main Sheet']
    for r in range(3, ws_main.max_row + 1):
        vehicle = ws_main.cell(r, 1).value
        employee = ws_main.cell(r, 2).value
        manager = ws_main.cell(r, 3).value
        start_time = ws_main.cell(r, 4).value
        field_notes = ws_main.cell(r, 6).value
        
        if not employee and not vehicle:
            continue
        
        emp = str(employee).strip() if employee else ''
        veh = str(vehicle).strip() if vehicle else ''
        mgr = str(manager).strip() if manager else ''
        if mgr.startswith('zzzz'):
            mgr = ''
        
        st = ''
        if start_time:
            st_str = str(start_time)
            if ':' in st_str:
                parts = st_str.split(':')
                st = f"{parts[0]}:{parts[1]}"
        
        fn = str(field_notes).strip() if field_notes else ''
        
        # Detect JCB rows and mark everything below as left
        if emp.upper().startswith('JCB'):
            jcb_reached = True
        
        is_left = jcb_reached
        
        # Parse daily job assignments (cols 7-20: 7 days x 2 cols AM/PM)
        # Wed=7/8, Thu=9/10, Fri=11/12, Sat=13/14, Sun=15/16, Mon=17/18, Tue=19/20
        # Map to our 0-6 (Mon-Sun) index
        excel_day_cols = {
            0: (17, 18),  # Monday
            1: (19, 20),  # Tuesday
            2: (7, 8),    # Wednesday
            3: (9, 10),   # Thursday
            4: (11, 12),  # Friday
            5: (13, 14),  # Saturday
            6: (15, 16),  # Sunday
        }
        
        note_color, note_color_id = auto_color_for_notes(fn)
        
        days = {}
        for day_idx in range(7):
            am_col, pm_col = excel_day_cols[day_idx]
            am_raw = ws_main.cell(r, am_col).value
            pm_raw = ws_main.cell(r, pm_col).value
            
            am_job = fuzzy_match_job(str(am_raw) if am_raw else '')
            pm_job = fuzzy_match_job(str(pm_raw) if pm_raw else '')
            
            days[str(day_idx)] = {
                'am': {'job': am_job, 'color': note_color, 'color_id': note_color_id},
                'pm': {'job': pm_job, 'color': note_color, 'color_id': note_color_id}
            }
        
        rows.append({
            'id': str(uuid.uuid4()),
            'employee_name': emp,
            'vehicle': veh,
            'implement': '',
            'manager': mgr,
            'start_time': st,
            'notes': fn,
            'groupColor': '',
            'left': is_left,
            'days': days
        })
    
    # Parse Harvest Staff
    if 'Harvest Staff' in wb.sheetnames:
        ws_harvest = wb['Harvest Staff']
        # Harvest days start at col 6 (Sun), col 7 (Mon), ..., col 12 (Sat)
        harvest_day_cols = {
            0: 7,   # Monday
            1: 8,   # Tuesday
            2: 9,   # Wednesday
            3: 10,  # Thursday
            4: 11,  # Friday
            5: 12,  # Saturday
            6: 6,   # Sunday
        }
        
        for r in range(3, ws_harvest.max_row + 1):
            role = ws_harvest.cell(r, 2).value
            name = ws_harvest.cell(r, 3).value
            manager = ws_harvest.cell(r, 4).value
            at_workshop = ws_harvest.cell(r, 5).value
            
            if not name:
                continue
            
            emp = str(name).strip()
            mgr = str(manager).strip() if manager else ''
            role_str = str(role).strip() if role else ''
            at_ws = str(at_workshop).strip() if at_workshop else ''
            
            st = ''
            if at_ws:
                m = re.match(r'(\d+[:.]\d+\s*[AaPp][Mm]?)', at_ws)
                if m:
                    st = m.group(1).replace('.', ':')
            
            note_color, note_color_id = auto_color_for_notes(at_ws)
            
            days = {}
            for day_idx in range(7):
                col = harvest_day_cols[day_idx]
                raw = ws_harvest.cell(r, col).value
                job = fuzzy_match_job(str(raw) if raw else '')
                days[str(day_idx)] = {
                    'am': {'job': job, 'color': note_color, 'color_id': note_color_id},
                    'pm': {'job': job, 'color': note_color, 'color_id': note_color_id}
                }
            
            rows.append({
                'id': str(uuid.uuid4()),
                'employee_name': emp,
                'vehicle': role_str,
                'implement': '',
                'manager': mgr,
                'start_time': st,
                'notes': at_ws,
                'groupColor': '',
                'left': False,
                'days': days
            })
    
    # Update jobs from Excel
    if 'Jobs' in wb.sheetnames:
        ws_jobs = wb['Jobs']
        jobs_from_excel = []
        for r in range(1, ws_jobs.max_row + 1):
            v = ws_jobs.cell(r, 1).value
            if v and str(v).strip():
                jobs_from_excel.append(str(v).strip())
        if 'Wet Day Jobs' in wb.sheetnames:
            ws_wet = wb['Wet Day Jobs']
            for r in range(1, ws_wet.max_row + 1):
                v = ws_wet.cell(r, 1).value
                if v and str(v).strip():
                    jobs_from_excel.append(str(v).strip())
        seen = set()
        unique_jobs = []
        for j in jobs_from_excel:
            if j not in seen:
                seen.add(j)
                unique_jobs.append(j)
        await db.workplan_jobs.delete_many({})
        for i, name in enumerate(unique_jobs):
            await db.workplan_jobs.insert_one({"id": str(uuid.uuid4()), "name": name, "order": i})
    
    # Save workplan
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc)
    monday = today - timedelta(days=today.weekday())
    week_start = monday.strftime('%Y-%m-%d')
    
    await db.workplan.update_one(
        {"key": "current"},
        {"$set": {
            "key": "current",
            "week_start": week_start,
            "draft_rows": rows,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }},
        upsert=True
    )
    
    active = sum(1 for r in rows if not r.get('left', False))
    left = sum(1 for r in rows if r.get('left', False))
    
    return {
        "success": True,
        "total_rows": len(rows),
        "active_rows": active,
        "left_rows": left,
        "jobs_updated": True
    }

@app.get("/api/workplan/costing")
async def get_workplan_costing(from_date: str = None, until_date: str = None):
    """Calculate % breakdown by (area/crop + job). Aggregates current + archived weeks.
    Optional from_date/until_date (YYYY-MM-DD) filter which days to include."""
    
    all_colors = await db.workplan_colors.find({}, {"_id": 0}).to_list(length=None)
    color_lookup = {c["id"]: c for c in all_colors}
    color_by_hex = {c["color"]: c for c in all_colors}
    
    # Collect all week documents (current + archives)
    week_docs = []
    current = await db.workplan.find_one({"key": "current"}, {"_id": 0})
    if current and current.get("draft_rows"):
        week_docs.append({"week_start": current.get("week_start"), "rows": current.get("draft_rows", [])})
    archives = await db.workplan_archive.find({}, {"_id": 0}).to_list(length=None)
    for a in archives:
        week_docs.append({"week_start": a.get("week_start"), "rows": a.get("rows", [])})
    
    combined = {}
    left_combined = {}
    total_cells = 0
    left_total = 0
    
    fd = None
    ud = None
    if from_date:
        try: fd = datetime.strptime(from_date, "%Y-%m-%d").date()
        except ValueError: pass
    if until_date:
        try: ud = datetime.strptime(until_date, "%Y-%m-%d").date()
        except ValueError: pass
    
    for week_doc in week_docs:
        ws = week_doc.get("week_start")
        if not ws:
            continue
        try:
            week_monday = datetime.strptime(ws, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue
        
        for row in week_doc.get("rows", []):
            is_left = row.get('left', False)
            days = row.get('days', {})
            if isinstance(days, list):
                day_items = list(enumerate(days))
            else:
                day_items = [(int(k), v) for k, v in days.items()]
            
            for day_idx, day_data in day_items:
                day_date = week_monday + timedelta(days=int(day_idx))
                if fd and day_date < fd:
                    continue
                if ud and day_date > ud:
                    continue
                
                for period in ['am', 'pm']:
                    cell = day_data.get(period, {})
                    job = cell.get('job', '').strip()
                    if not job:
                        continue
                    color = cell.get('color', '')
                    color_id = cell.get('color_id', '')
                    area = 'Unassigned'
                    if color_id and color_id in color_lookup:
                        area = color_lookup[color_id]['name']
                    elif color and color in color_by_hex:
                        area = color_by_hex[color]['name']
                    key = f"{area}, {job}"
                    if is_left:
                        left_total += 1
                        left_combined[key] = left_combined.get(key, 0) + 1
                    else:
                        total_cells += 1
                        combined[key] = combined.get(key, 0) + 1
    
    def to_breakdown(counts, total):
        return sorted([
            {"name": k, "area": k.split(", ", 1)[0], "job": k.split(", ", 1)[1] if ", " in k else k,
             "count": v, "percent": round(v / total * 100, 1) if total > 0 else 0}
            for k, v in counts.items()
        ], key=lambda x: -x["count"])
    
    return {
        "combined_breakdown": to_breakdown(combined, total_cells),
        "total_cells": total_cells,
        "left_combined_breakdown": to_breakdown(left_combined, left_total),
        "left_total_cells": left_total,
        "weeks_included": len(week_docs)
    }

# --- One-time data migration: import JSON exports from the old Emergent app ---
import json as _json
from fastapi.responses import HTMLResponse

IMPORTABLE_COLLECTIONS = ["assets", "checklist_templates", "staff", "repair_status", "checklists"]


# ---- One-click copy of the live data from the old Emergent app ----
# The old app's API is readable over the internet, so this server pulls the
# records straight across rather than anyone shifting big files about. Safe to
# run more than once: records are matched on their id and updated in place, so
# a second run just tops up anything added since.

EMERGENT_SOURCE_URL = os.environ.get("EMERGENT_SOURCE_URL", "https://checklist-capture.emergent.host")
PULL_PAGE_SIZE = 200

async def _pull_progress(**fields):
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    await db.pull_status.update_one({"key": "current"}, {"$set": fields}, upsert=True)

async def _save_records(collection: str, records: list) -> int:
    """Write records into a collection, matched on their id so re-runs update
    rather than duplicate."""
    saved = 0
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec.pop("_id", None)
        rid = rec.get("id")
        if rid:
            await db[collection].update_one({"id": rid}, {"$set": rec}, upsert=True)
        else:
            await db[collection].insert_one(rec)
        saved += 1
    return saved

async def _run_emergent_pull(source: str, include_photos: bool, resume: bool = True):
    started = datetime.now(timezone.utc).isoformat()
    totals = {}
    try:
        await _pull_progress(state="running", started_at=started, source=source,
                             totals={}, message="Starting…", error=None, finished_at=None)
        async with httpx.AsyncClient(timeout=120, follow_redirects=True) as hc:

            # --- the simple one-request collections ---
            simple = [
                ("staff", "/api/staff"),
                ("assets", "/api/assets"),
                ("service_check_templates", "/api/service-check-templates"),
                ("repair_status", "/api/repair-status/bulk"),
                ("workplan_jobs", "/api/workplan/jobs"),
                ("workplan_colors", "/api/workplan/colors"),
            ]
            for coll, path in simple:
                await _pull_progress(message=f"Copying {coll}…", totals=totals)
                try:
                    r = await hc.get(f"{source}{path}")
                    if r.status_code != 200:
                        totals[coll] = f"skipped (source returned {r.status_code})"
                        continue
                    data = r.json()
                    if isinstance(data, dict):
                        # Either one record, or a map keyed by id (repair-status/bulk)
                        if "id" in data or "check_type" in data:
                            data = [data]
                        else:
                            data = [v for v in data.values() if isinstance(v, dict)]
                    totals[coll] = await _save_records(coll, data if isinstance(data, list) else [])
                except Exception as e:
                    totals[coll] = f"failed ({str(e)[:80]})"
                await _pull_progress(totals=totals)

            # --- checklist templates: one request per check type ---
            await _pull_progress(message="Copying checklist templates…", totals=totals)
            try:
                types = {a.get("check_type") for a in await db.assets.find({}, {"_id": 0, "check_type": 1}).to_list(length=10000)}
                tcount = 0
                for ct in types:
                    if isinstance(ct, dict):
                        ct = ct.get("check_type")
                    if not ct:
                        continue
                    r = await hc.get(f"{source}/api/checklist-templates/{ct}")
                    if r.status_code == 200:
                        data = r.json()
                        tcount += await _save_records("checklist_templates", data if isinstance(data, list) else [data])
                totals["checklist_templates"] = tcount
            except Exception as e:
                totals["checklist_templates"] = f"failed ({str(e)[:80]})"
            await _pull_progress(totals=totals)

            # --- the big one: every check, a page at a time ---
            # Resume where a previous interrupted run got to, so a restart
            # doesn't mean starting the whole lot again.
            prev = await db.pull_status.find_one({"key": "current"}, {"_id": 0})
            skip = int((prev or {}).get("next_skip") or 0) if resume else 0
            done = int((prev or {}).get("totals", {}).get("checklists") or 0) if resume and skip else 0
            with_photos = []
            while True:
                await _pull_progress(message=f"Copying checks… {done} so far", totals=totals)
                r = await hc.get(f"{source}/api/checklists", params={"limit": PULL_PAGE_SIZE, "skip": skip})
                if r.status_code != 200:
                    raise Exception(f"source returned {r.status_code} fetching checks")
                page = r.json()
                if not isinstance(page, list) or not page:
                    break
                done += await _save_records("checklists", page)
                if include_photos:
                    for rec in page:
                        items = rec.get("checklist_items") or []
                        has = any((i.get("photos") or []) for i in items) or (rec.get("workshop_photos") or [])
                        if has and rec.get("id"):
                            with_photos.append(rec["id"])
                skip += PULL_PAGE_SIZE
                totals["checklists"] = done
                await _pull_progress(totals=totals, next_skip=skip)
                await asyncio.sleep(0.4)  # don't hammer the database
                if len(page) < PULL_PAGE_SIZE:
                    break

            # --- photos: only for the checks that actually have them ---
            if include_photos and with_photos:
                got = 0
                for i, cid in enumerate(with_photos):
                    if i % 20 == 0:
                        await _pull_progress(message=f"Copying photos… {i} of {len(with_photos)} checks", totals=totals)
                    try:
                        r = await hc.get(f"{source}/api/checklists/{cid}")
                        if r.status_code == 200:
                            rec = r.json()
                            if isinstance(rec, dict):
                                rec.pop("_id", None)
                                await db.checklists.update_one({"id": cid}, {"$set": rec}, upsert=True)
                                got += 1
                    except Exception:
                        pass
                totals["checks_with_photos"] = got

        try:
            await invalidate_cache()
        except Exception:
            pass
        await _pull_progress(state="finished", message="Done", totals=totals,
                             finished_at=datetime.now(timezone.utc).isoformat())
    except Exception as e:
        await _pull_progress(state="failed", error=str(e)[:300], totals=totals,
                             finished_at=datetime.now(timezone.utc).isoformat())

@app.post("/api/admin/pull-from-emergent")
async def pull_from_emergent(password: str = Form(...), include_photos: bool = Form(False),
                             source: str = Form(None), resume: bool = Form(True)):
    """Copy the live records across from the old Emergent app."""
    if not _admin_password_ok(password):
        raise HTTPException(status_code=401, detail="Wrong admin password.")
    current = await db.pull_status.find_one({"key": "current"}, {"_id": 0})
    if current and current.get("state") == "running":
        # If nothing has moved for a few minutes the previous run died with a
        # restart — let a new one take over rather than blocking forever.
        alive = False
        try:
            last = datetime.fromisoformat(current.get("updated_at"))
            alive = (datetime.now(timezone.utc) - last) < timedelta(minutes=4)
        except (TypeError, ValueError):
            alive = False
        if alive:
            raise HTTPException(status_code=409, detail="A copy is already running — watch its progress below.")
    src = (source or EMERGENT_SOURCE_URL).rstrip("/")
    asyncio.create_task(_run_emergent_pull(src, include_photos, resume))
    return {"started": True, "source": src, "resuming": bool(resume and (current or {}).get("next_skip"))}

@app.get("/api/admin/pull-status")
async def pull_status():
    """How the copy is getting on."""
    doc = await db.pull_status.find_one({"key": "current"}, {"_id": 0})
    return doc or {"state": "idle"}


def _admin_password_ok(password: str) -> bool:
    expected = os.environ.get("REACT_APP_ADMIN_PASSWORD")
    return bool(expected) and password == expected


@app.post("/api/admin/import-data")
async def import_data(
    collection: str = Form(...),
    password: str = Form(...),
    file: UploadFile = File(...),
):
    """Replace one collection's contents with records from an exported JSON file."""
    if not _admin_password_ok(password):
        raise HTTPException(status_code=401, detail="Wrong admin password.")
    if collection not in IMPORTABLE_COLLECTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown data type '{collection}'.")

    raw = await file.read()
    try:
        docs = _json.loads(raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"That file is not valid JSON: {e}")
    if not isinstance(docs, list):
        raise HTTPException(status_code=400, detail="Expected a JSON file containing a list of records.")

    for d in docs:
        if isinstance(d, dict):
            d.pop("_id", None)  # let MongoDB assign fresh internal ids

    coll = db[collection]
    deleted = (await coll.delete_many({})).deleted_count

    inserted = 0
    batch = []
    for d in docs:
        batch.append(d)
        if len(batch) >= 200:
            await coll.insert_many(batch)
            inserted += len(batch)
            batch = []
    if batch:
        await coll.insert_many(batch)
        inserted += len(batch)

    try:
        await invalidate_cache()
    except Exception:
        pass

    return {"collection": collection, "replaced": deleted, "imported": inserted}


@app.get("/import", response_class=HTMLResponse)
async def import_page():
    """Simple browser page for importing exported data files."""
    return """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Data Import - Machine Checklist</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 640px; margin: 40px auto; padding: 0 16px; color: #1a202c; }
  h1 { font-size: 1.4rem; } .card { border: 1px solid #cbd5e0; border-radius: 8px; padding: 16px; margin: 12px 0; }
  input, button { font-size: 1rem; padding: 8px; margin: 4px 0; }
  button { background: #2f855a; color: #fff; border: 0; border-radius: 6px; padding: 10px 18px; cursor: pointer; }
  button:disabled { background: #a0aec0; }
  .ok { color: #2f855a; } .err { color: #c53030; } li { margin: 4px 0; }
</style>
</head>
<body>
<h1>Set up this app's data</h1>

<div class="card">
  <h2 style="font-size:1.1rem;margin:0 0 6px">Copy everything from the old app</h2>
  <p style="margin:0 0 10px">Brings the checks, repairs, machines, staff and templates
  across from the old Emergent app. Use this first if the database is empty &mdash; it
  restores the staff list, so people can log in again.</p>
  <label>Admin password<br><input type="password" id="pullpw" style="width:100%"></label><br>
  <label style="display:block;margin:8px 0"><input type="checkbox" id="pullphotos"> Include photos
  (much slower and far more storage &mdash; leave unticked unless you're sure)</label>
  <button id="pullgo">Start copy</button>
  <div id="pullstatus" style="margin-top:12px;font-size:.95rem"></div>
</div>

<h2 style="font-size:1.1rem;margin-top:28px">Or import from files</h2>
<p>Select the exported <b>.json</b> files (assets, checklists, staff, repair_status,
checklist_templates). Each file <b>replaces</b> that data type entirely, so only pick
the ones you mean to bring across.</p>
<div class="card">
  <label>Admin password<br><input type="password" id="pw" style="width:100%"></label><br>
  <label>Export files<br><input type="file" id="files" multiple accept=".json"></label><br>
  <button id="go">Import selected files</button>
</div>
<ul id="log"></ul>
<script>
// --- copy from the old app ---
function renderPull(d) {
  var el = document.getElementById('pullstatus');
  if (!d || !d.state || d.state === 'idle') { el.innerHTML = ''; return; }
  var head = '';
  if (d.state === 'running') head = '<b>In progress</b> &mdash; ' + (d.message || '');
  else if (d.state === 'finished') head = '<b class="ok">Finished</b>';
  else if (d.state === 'interrupted') head = '<b style="color:#c05621">Interrupted</b> &mdash; ' + (d.message || '');
  else if (d.state === 'failed') head = '<b class="err">Stopped</b> &mdash; ' + (d.error || '');
  var rows = '';
  if (d.totals) {
    for (var k in d.totals) rows += '<li>' + k.replace(/_/g, ' ') + ': <b>' + d.totals[k] + '</b></li>';
  }
  el.innerHTML = head + (rows ? '<ul>' + rows + '</ul>' : '');
}
async function pollPull() {
  try {
    var r = await fetch('/api/admin/pull-status');
    if (r.ok) renderPull(await r.json());
  } catch (e) {}
}
pollPull();
setInterval(pollPull, 4000);
document.getElementById('pullgo').onclick = async function () {
  var pw = document.getElementById('pullpw').value;
  if (!pw) { alert('Enter the admin password first'); return; }
  this.disabled = true;
  var fd = new FormData();
  fd.append('password', pw);
  fd.append('include_photos', document.getElementById('pullphotos').checked ? 'true' : 'false');
  try {
    var r = await fetch('/api/admin/pull-from-emergent', { method: 'POST', body: fd });
    var d = await r.json().catch(function () { return {}; });
    if (!r.ok) alert(d.detail || 'Could not start the copy');
  } catch (e) { alert('Could not start the copy'); }
  this.disabled = false;
  pollPull();
};

document.getElementById('go').onclick = async function () {
  const pw = document.getElementById('pw').value;
  const files = document.getElementById('files').files;
  const log = document.getElementById('log');
  const btn = this;
  if (!pw) { alert('Enter the admin password first.'); return; }
  if (!files.length) { alert('Choose at least one .json export file.'); return; }
  btn.disabled = true;
  for (const f of files) {
    const name = f.name.replace(/\\.json$/i, '');
    const li = document.createElement('li');
    li.textContent = f.name + ' — importing...';
    log.appendChild(li);
    const fd = new FormData();
    fd.append('collection', name);
    fd.append('password', pw);
    fd.append('file', f);
    try {
      const r = await fetch('/api/admin/import-data', { method: 'POST', body: fd });
      const j = await r.json();
      if (r.ok) {
        li.className = 'ok';
        li.textContent = f.name + ' — done: ' + j.imported + ' records imported (replaced ' + j.replaced + ')';
      } else {
        li.className = 'err';
        li.textContent = f.name + ' — failed: ' + (j.detail || r.status);
      }
    } catch (e) {
      li.className = 'err';
      li.textContent = f.name + ' — failed: ' + e;
    }
  }
  btn.disabled = false;
};
</script>
</body>
</html>"""


# --- Serve the React frontend build (single-service deployment) ---
# When the frontend has been built (frontend/build exists), the backend serves it
# directly, so the whole app runs as ONE service. During local development with
# the React dev server this block is skipped automatically.
from pathlib import Path
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

FRONTEND_BUILD = Path(__file__).resolve().parent.parent / "frontend" / "build"
if FRONTEND_BUILD.is_dir():
    app.mount("/static", StaticFiles(directory=FRONTEND_BUILD / "static"), name="static")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        candidate = FRONTEND_BUILD / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(FRONTEND_BUILD / "index.html")



if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)