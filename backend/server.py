from fastapi import FastAPI, APIRouter, HTTPException, BackgroundTasks, Header
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
import os
import logging
import secrets
import asyncio
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr, ConfigDict
from typing import List, Optional
from datetime import datetime, timezone
import requests
from html import escape
from email_utils import send_email

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

mongo_url = os.environ.get('MONGO_URL', '').strip()
db_name = os.environ.get('DB_NAME', 'primal_origins').strip()

client: Optional[AsyncIOMotorClient] = None
db = None


def get_db():
    global client, db
    if db is not None:
        return db
    if not mongo_url:
        logger.warning("MONGO_URL is not set.")
        return None
    try:
        client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=5000)
        db = client[db_name]
        logger.info("MongoDB client connected successfully.")
        return db
    except Exception as e:
        logger.error(f"MongoDB connection initialization failed: {e}")
        return None


# Attempt initial connection, but never crash the server at startup if cluster is paused/resuming
if mongo_url:
    try:
        get_db()
    except Exception as e:
        logger.warning(f"Initial MongoDB connection attempt deferred (cluster may be resuming): {e}")
else:
    logger.warning("MONGO_URL environment variable is NOT set.")

WEBHOOK_URL = os.environ.get('GOOGLE_SHEET_WEBHOOK_URL', '').strip()
CONTACT_NOTIFY_EMAIL = os.environ.get('CONTACT_NOTIFY_EMAIL', '').strip()
WAITLIST_NOTIFY_EMAIL = os.environ.get('WAITLIST_NOTIFY_EMAIL', '').strip() or CONTACT_NOTIFY_EMAIL
SITE_URL = (os.environ.get('SITE_URL', 'https://primal-origins.com').strip() or 'https://primal-origins.com').rstrip('/')
TURNSTILE_SECRET_KEY = os.environ.get('TURNSTILE_SECRET_KEY', '').strip()
ADMIN_TEST_KEY = os.environ.get('ADMIN_TEST_KEY', '').strip()

if not WEBHOOK_URL:
    logger.warning("GOOGLE_SHEET_WEBHOOK_URL is not set. Signups will not sync to Google Sheets.")
if not TURNSTILE_SECRET_KEY:
    logger.info("TURNSTILE_SECRET_KEY is not set. Turnstile verification will be skipped.")

app = FastAPI(title="Primal Origins API")
api_router = APIRouter(prefix="/api")


# ---------- Models ----------
class ClaimCreate(BaseModel):
    name: str
    email: EmailStr
    referral_code: Optional[str] = None
    turnstile_token: Optional[str] = None


class ClaimResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str
    name: str
    email: EmailStr
    referral_code: str
    referred_by: Optional[str] = None
    wave: Optional[str] = None
    created_at: str
    email_sent: Optional[bool] = None


class ContactCreate(BaseModel):
    name: str
    email: EmailStr
    topic: Optional[str] = "General Enquiry"
    message: str
    turnstile_token: Optional[str] = None


# ---------- Helpers ----------
def generate_referral_code(name: str) -> str:
    prefix = ''.join([c for c in name.upper() if c.isalpha()])[:3] or "ECO"
    token = secrets.token_hex(3).upper()
    return f"ECHO-{prefix}-{token}"


async def verify_turnstile(token: str) -> bool:
    if not TURNSTILE_SECRET_KEY:
        # Not configured yet; don't block signups, just skip the check.
        return True
    if not token:
        logger.warning("Turnstile token missing in request while TURNSTILE_SECRET_KEY is active.")
        return False
    try:
        def _post():
            return requests.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={"secret": TURNSTILE_SECRET_KEY, "response": token},
                timeout=10,
            )
        resp = await asyncio.to_thread(_post)
        res_data = resp.json()
        success = bool(res_data.get("success"))
        if not success:
            logger.warning(f"Turnstile verification rejected: {res_data}")
        return success
    except Exception as e:
        logger.error(f"Turnstile verification network error: {e}")
        return False


async def forward_to_webhook(payload: dict):
    if not WEBHOOK_URL:
        logger.warning("No GOOGLE_SHEET_WEBHOOK_URL configured; skipping Google Sheet forward.")
        return
    try:
        def _post():
            return requests.post(WEBHOOK_URL, json=payload, timeout=10)
        resp = await asyncio.to_thread(_post)
        logger.info(f"Google Sheet webhook forward status: {resp.status_code}")
        if resp.status_code >= 400:
            logger.error(f"Google Sheet webhook returned error ({resp.status_code}): {resp.text}")
    except Exception as e:
        logger.error(f"Google Sheet webhook forward failed: {e}")


WAVE_1_LIMIT = 1000
WAVE_2_LIMIT = 5000


def determine_wave(existing_count: int) -> str:
    if existing_count < WAVE_1_LIMIT:
        return "wave_1"
    if existing_count < WAVE_2_LIMIT:
        return "wave_2"
    return "wave_3"


async def send_waitlist_welcome_email(doc: dict) -> tuple[bool, Optional[str]]:
    first_name = (doc.get("name") or "there").split()[0]
    referral_code = doc["referral_code"]
    invite_link = f"{SITE_URL}/echo?ref={referral_code}#joinbeta"
    wave = doc.get("wave") or "wave_1"

    wave_copy = {
        "wave_1": {
            "subject": "You're in Wave 1: Welcome to Echo Early Access",
            "heading": f"Welcome to Wave 1, {escape(first_name)}.",
            "body_html": (
                '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'Your spot on the Echo Early Access waitlist is confirmed.'
                '</p>'
                '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'Unlike Tinder, Hinge, and Bumble&mdash;which profit from endless swiping&mdash;Echo is built for genuine compatibility and 100% ID-verified accountability. '
                'To keep local match quality high from day one, we are opening access in <strong>Rolling Waves</strong>, starting with <strong>Wave 1: The Founding 1,000.</strong>'
                '</p>'
                '<p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'We&rsquo;ll notify you the moment your wave unlocks. Until then, you can skip the queue and unlock paid tiers for free by inviting single friends who want a better dating standard.'
                '</p>'
            ),
            "currency": "",
        },
        "wave_2": {
            "subject": "You're in Wave 2: Welcome to Echo Early Access",
            "heading": f"Welcome to Wave 2, {escape(first_name)}.",
            "body_html": (
                '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'Your spot in <strong>Wave 2 (Inner-Circle 5,000)</strong> on the Echo Early Access waitlist is confirmed.'
                '</p>'
                '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'While Wave 1 (The Founding 1,000) sets our initial foundation, Wave 2 expands local match density across Melbourne&mdash;still carefully paced so you never hit a ghost town or endless swipe fatigue like on Tinder, Hinge, or Bumble.'
                '</p>'
                '<p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'We&rsquo;ll let you know as soon as Wave 2 opens for onboarding and ID verification. In the meantime, share your invite link to move up and unlock paid tiers for free.'
                '</p>'
            ),
            "currency": " AUD",
        },
        "wave_3": {
            "subject": "You're in Wave 3: Welcome to Echo Early Access",
            "heading": f"Welcome to Wave 3, {escape(first_name)}.",
            "body_html": (
                '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'Your spot in <strong>Wave 3 (Metro 15,000)</strong> on the Echo Early Access waitlist is confirmed.'
                '</p>'
                '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'We roll out Echo in waves&mdash;starting with Wave 1 (Founding 1,000) and Wave 2 (Inner-Circle 5,000)&mdash;so every wave enters an active, ID-verified community built on Calculated Resonance rather than swipe-addiction mechanics.'
                '</p>'
                '<p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#d4d4d8">'
                'We&rsquo;ll notify you when Wave 3 opens its doors. Want earlier access and free upgrades? Invite single friends using your code below.'
                '</p>'
            ),
            "currency": " AUD",
        },
    }
    tpl = wave_copy.get(wave, wave_copy["wave_1"])
    subject = tpl["subject"]
    currency = tpl["currency"]
    html = (
        '<table role="presentation" width="100%" style="max-width:600px;margin:0 auto;background:#09090b;color:#f4f4f5;border-radius:12px;border:1px solid #27272a">'
        '<tr><td style="padding:32px 28px;font-family:Arial,sans-serif">'
        '<p style="margin:0 0 8px;font-size:11px;letter-spacing:0.2em;text-transform:uppercase;color:#00e5ff">ECHO BY PRIMAL ORIGINS</p>'
        f'<h2 style="margin:0 0 16px;font-size:24px;color:#ffffff">{tpl["heading"]}</h2>'
        f'{tpl["body_html"]}'
        '<div style="background:#18181b;border:1px solid #27272a;border-radius:8px;padding:18px;margin:20px 0">'
        '<p style="margin:0 0 6px;font-size:11px;letter-spacing:0.15em;text-transform:uppercase;color:#a1a1aa">YOUR PERSONAL REFERRAL CODE</p>'
        f'<p style="margin:0 0 16px;font-family:monospace;font-size:20px;font-weight:bold;letter-spacing:0.08em;color:#00e5ff">{escape(referral_code)}</p>'
        '<p style="margin:0 0 10px;font-size:13px;font-weight:bold;color:#ffffff">Unlock Paid Tiers Automatically (Once Your Friends Verify):</p>'
        '<ul style="margin:0 0 16px;padding-left:18px;font-size:13px;line-height:1.6;color:#d4d4d8">'
        f'<li style="margin-bottom:8px"><strong>5 Verified Referrals &rarr; Unlock Professional Tier</strong> (Worth $39.90{currency}/mo: unlimited high-resonance matches &amp; reports, priority visibility, 3 direct messages, 2 monthly boosts, and 3 relationship coaching requests)</li>'
        f'<li><strong>20 Verified Referrals &rarr; Unlock Elite Tier</strong> (Worth $69.90{currency}/mo: everything in Professional, 10 direct messages, weekly boosts, 5 relationship coaching requests, and access to quarterly curated events)</li>'
        '</ul>'
        f'<p style="margin:0 0 16px;font-size:13px;word-break:break-all"><a href="{escape(invite_link)}" style="color:#00e5ff;text-decoration:underline">{escape(invite_link)}</a></p>'
        f'<a href="{escape(invite_link)}" style="display:inline-block;background:#00e5ff;color:#000000;font-weight:bold;font-size:14px;padding:12px 22px;border-radius:6px;text-decoration:none">Share Your Invite Link</a>'
        '</div>'
        '<p style="margin:24px 0 0;font-size:12px;line-height:1.5;color:#71717a">'
        'Sent by Primal Origins. We never ask for your password or card details by email.'
        '</p>'
        '</td></tr></table>'
    )
    try:
        message_id = await send_email(
            to=doc["email"],
            subject=subject,
            html=html,
        )
        if message_id:
            logger.info(f"Waitlist welcome email ({wave}) sent to {doc['email']} (id={message_id})")
            return True, message_id
        return False, None
    except Exception as e:
        logger.error(f"Waitlist welcome email ({wave}) failed for {doc['email']}: {e}")
        return False, None


async def send_milestone_email(doc: dict, tier: str) -> tuple[bool, Optional[str]]:
    first_name = (doc.get("name") or "there").split()[0]
    referral_code = doc["referral_code"]
    invite_link = f"{SITE_URL}/echo?ref={referral_code}#joinbeta"

    if tier == "elite":
        subject = "Top tier unlocked: Welcome to Echo Elite"
        heading = f"You made it to the top, {escape(first_name)}."
        intro_html = (
            '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
            'Twenty people have joined Echo through your invite link, unlocking our highest membership tier&mdash;'
            '<strong>Echo Elite</strong> (worth $69.90 AUD/mo)&mdash;at zero cost.'
            '</p>'
            '<p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#d4d4d8">'
            'Thank you for helping build a high-accountability dating community in Melbourne. '
            'Your <strong>Elite</strong> status is locked to this email address and will activate automatically when your wave opens and you verify your profile.'
            '</p>'
        )
        card_title = "UNLOCKED TIER: Tier 3: Elite"
        perks_heading = "YOUR FULL ELITE ACCESS INCLUDES:"
        perks = [
            "Everything in Premium and Professional (unlimited discovery, instant matches, &gt;70% high-resonance breakdowns, unlimited Resonance Reports, and priority placement)",
            "10 direct messages before a mutual match",
            "4 x 30-minute visibility boosts (weekly peaks)",
            "5 real-time human relationship coaching requests per month",
            "Access to 1 curated virtual or in-person dating event per quarter",
        ]
        next_goal_html = ""
        cta_label = "Keep Sharing Your Link"
    else:
        subject = "You've unlocked Echo Professional (5 Referrals Complete)"
        heading = f"You're in, {escape(first_name)}. Welcome to Professional."
        intro_html = (
            '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#d4d4d8">'
            'Five people have joined Echo using your invite link, which means you have officially unlocked the '
            '<strong>Professional</strong> tier (worth $39.90 AUD/mo) for free.'
            '</p>'
            '<p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#d4d4d8">'
            'Your upgraded status is linked to this email address and will activate automatically once your wave opens and you complete ID verification inside the app.'
            '</p>'
        )
        card_title = "UNLOCKED TIER: Tier 2: Professional"
        perks_heading = "WHAT YOU GET:"
        perks = [
            "Unlimited daily discovery and instant match visibility",
            "Access to high-resonance matches (&gt;70%) with colour-coded compatibility tiers (Bronze, Silver, Gold)",
            "Unlimited Resonance Reports &amp; advanced lifestyle/values filters",
            "Priority placement in high-resonance stacks",
            "3 direct messages before a mutual match",
            "2 x 30-minute visibility boosts per month",
            "3 real-time human relationship coaching requests per month",
        ]
        next_goal_html = (
            '<p style="margin:14px 0 6px;font-size:12px;font-weight:bold;letter-spacing:0.1em;text-transform:uppercase;color:#00e5ff">NEXT GOAL &mdash; 20 REFERRALS (ELITE TIER):</p>'
            '<p style="margin:0 0 16px;font-size:13px;line-height:1.5;color:#d4d4d8">'
            'Share your link with 15 more friends to unlock <strong>Elite</strong> (worth $69.90 AUD/mo), including 10 direct messages, weekly boosts, 5 coaching requests, and quarterly curated events.'
            '</p>'
        )
        cta_label = "Share Your Invite Link"

    perks_li = "".join(f'<li style="margin-bottom:6px">{p}</li>' for p in perks)
    html = (
        '<table role="presentation" width="100%" style="max-width:600px;margin:0 auto;background:#09090b;color:#f4f4f5;border-radius:12px;border:1px solid #27272a">'
        '<tr><td style="padding:32px 28px;font-family:Arial,sans-serif">'
        '<p style="margin:0 0 8px;font-size:11px;letter-spacing:0.2em;text-transform:uppercase;color:#00e5ff">ECHO BY PRIMAL ORIGINS</p>'
        f'<h2 style="margin:0 0 16px;font-size:24px;color:#ffffff">{heading}</h2>'
        f'{intro_html}'
        '<div style="background:#18181b;border:1px solid #27272a;border-radius:8px;padding:18px;margin:20px 0">'
        f'<p style="margin:0 0 10px;font-size:12px;font-weight:bold;letter-spacing:0.12em;text-transform:uppercase;color:#00e5ff">{card_title}</p>'
        f'<p style="margin:0 0 8px;font-size:12px;font-weight:bold;letter-spacing:0.08em;text-transform:uppercase;color:#a1a1aa">{perks_heading}</p>'
        f'<ul style="margin:0 0 14px;padding-left:18px;font-size:13px;line-height:1.6;color:#d4d4d8">{perks_li}</ul>'
        f'{next_goal_html}'
        '<p style="margin:0 0 6px;font-size:11px;letter-spacing:0.15em;text-transform:uppercase;color:#a1a1aa">YOUR PERSONAL REFERRAL CODE</p>'
        f'<p style="margin:0 0 14px;font-family:monospace;font-size:18px;font-weight:bold;letter-spacing:0.08em;color:#00e5ff">{escape(referral_code)}</p>'
        f'<p style="margin:0 0 16px;font-size:13px;word-break:break-all"><a href="{escape(invite_link)}" style="color:#00e5ff;text-decoration:underline">{escape(invite_link)}</a></p>'
        f'<a href="{escape(invite_link)}" style="display:inline-block;background:#00e5ff;color:#000000;font-weight:bold;font-size:14px;padding:12px 22px;border-radius:6px;text-decoration:none">{cta_label}</a>'
        '</div>'
        '<p style="margin:24px 0 0;font-size:12px;line-height:1.5;color:#71717a">'
        'Sent by Primal Origins. We never ask for your password or card details by email.'
        '</p>'
        '</td></tr></table>'
    )
    try:
        message_id = await send_email(to=doc["email"], subject=subject, html=html)
        if message_id:
            logger.info(f"Milestone ({tier}) email sent to {doc['email']} (id={message_id})")
            return True, message_id
        return False, None
    except Exception as e:
        logger.error(f"Milestone ({tier}) email failed for {doc['email']}: {e}")
        return False, None


async def process_referral_milestone(database, referred_by_code: str):
    if database is None or not referred_by_code:
        return
    try:
        referrer = await database.beta_signups.find_one_and_update(
            {"referral_code": referred_by_code},
            {"$inc": {"referral_count": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if not referrer:
            return

        count = int(referrer.get("referral_count") or 0)
        sent = referrer.get("milestones_sent") or []

        if count >= 5 and 5 not in sent:
            updated = await database.beta_signups.find_one_and_update(
                {"_id": referrer["_id"], "milestones_sent": {"$ne": 5}},
                {"$set": {"tier": "professional"}, "$addToSet": {"milestones_sent": 5}},
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                await send_milestone_email(updated, "professional")

        if count >= 20 and 20 not in sent:
            updated = await database.beta_signups.find_one_and_update(
                {"_id": referrer["_id"], "milestones_sent": {"$ne": 20}},
                {"$set": {"tier": "elite"}, "$addToSet": {"milestones_sent": 20}},
                return_document=ReturnDocument.AFTER,
            )
            if updated:
                await send_milestone_email(updated, "elite")
    except Exception as e:
        logger.error(f"Referral milestone processing failed for code {referred_by_code}: {e}")


async def notify_team_waitlist_signup(doc: dict, msg_id: Optional[str] = None):
    if not WAITLIST_NOTIFY_EMAIL:
        return
    subject = f"New Echo waitlist signup: {doc['name']}"
    email_status = f"Sent (Resend ID: {escape(msg_id)})" if msg_id else "Sent"
    html = (
        '<table role="presentation" width="100%" style="max-width:600px">'
        '<tr><td style="padding:24px;font-family:Arial,sans-serif;color:#1c1917">'
        '<h2 style="margin:0 0 12px;font-size:18px">New Echo Waitlist Signup</h2>'
        f'<p style="margin:6px 0"><strong>Name:</strong> {escape(doc["name"])}</p>'
        f'<p style="margin:6px 0"><strong>Email:</strong> {escape(doc["email"])}</p>'
        f'<p style="margin:6px 0"><strong>Referral Code:</strong> {escape(doc["referral_code"])}</p>'
        f'<p style="margin:6px 0"><strong>Referred By:</strong> {escape(doc.get("referred_by") or "None")}</p>'
        f'<p style="margin:6px 0"><strong>Welcome Email:</strong> {email_status}</p>'
        '</td></tr></table>'
    )
    try:
        await send_email(to=WAITLIST_NOTIFY_EMAIL, subject=subject, html=html)
    except Exception as e:
        logger.error(f"Waitlist team notification failed: {e}")


# ---------- Routes ----------
@app.get("/")
async def root():
    return {"status": "ok", "service": "Primal Origins API"}


@app.get("/health")
async def health():
    return {"status": "healthy"}


@api_router.get("/")
async def api_root():
    return {"message": "Primal Origins API"}


@api_router.post("/claim-spot", response_model=ClaimResponse)
async def claim_spot(input: ClaimCreate, background_tasks: BackgroundTasks):
    if not await verify_turnstile(input.turnstile_token):
        raise HTTPException(status_code=400, detail="Verification failed. Please try again.")

    database = get_db()
    existing = None
    if database is not None:
        try:
            existing = await database.beta_signups.find_one({"email": input.email.lower()})
        except Exception as e:
            logger.warning(f"Could not check existing signups in MongoDB: {e}")

    if existing:
        email_sent = bool(existing.get("welcome_email_sent"))
        if not email_sent:
            email_sent, msg_id = await send_waitlist_welcome_email(existing)
            if email_sent:
                if database is not None:
                    try:
                        await database.beta_signups.update_one(
                            {"id": existing["id"]},
                            {"$set": {"welcome_email_sent": True, "welcome_email_id": msg_id}},
                        )
                    except Exception as e:
                        logger.warning(f"Failed to update welcome_email_sent in MongoDB: {e}")
                if WAITLIST_NOTIFY_EMAIL:
                    background_tasks.add_task(notify_team_waitlist_signup, existing, msg_id)
        else:
            logger.info(f"Email '{input.email}' already registered and welcomed; returning existing referral code.")
        return ClaimResponse(
            id=existing["id"],
            name=existing["name"],
            email=existing["email"],
            referral_code=existing["referral_code"],
            referred_by=existing.get("referred_by"),
            wave=existing.get("wave") or "wave_1",
            created_at=existing["created_at"],
            email_sent=email_sent,
        )

    referred_by = None
    if input.referral_code:
        if database is not None:
            try:
                ref = await database.beta_signups.find_one({"referral_code": input.referral_code.strip().upper()})
                referred_by = ref["referral_code"] if ref else input.referral_code.strip().upper()
            except Exception as e:
                logger.warning(f"Could not validate referral code in MongoDB: {e}")
                referred_by = input.referral_code.strip().upper()
        else:
            referred_by = input.referral_code.strip().upper()

    # ensure unique code
    code = generate_referral_code(input.name)
    if database is not None:
        for _ in range(5):
            try:
                if not await database.beta_signups.find_one({"referral_code": code}):
                    break
                code = generate_referral_code(input.name)
            except Exception:
                break

    wave = "wave_1"
    if database is not None:
        try:
            total_signups = await database.beta_signups.count_documents({})
            wave = determine_wave(total_signups)
        except Exception as e:
            logger.warning(f"Could not count existing signups for wave assignment: {e}")

    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "id": secrets.token_hex(8),
        "name": input.name.strip(),
        "email": input.email.lower(),
        "referral_code": code,
        "referred_by": referred_by,
        "wave": wave,
        "referral_count": 0,
        "tier": "free",
        "milestones_sent": [],
        "created_at": now,
        "welcome_email_sent": False,
        "welcome_email_id": None,
    }
    if database is not None:
        try:
            await database.beta_signups.insert_one(doc)
        except Exception as e:
            logger.error(f"Failed to persist signup into MongoDB: {e}")
    else:
        logger.warning("MongoDB unavailable; signup not saved to DB, but sending email and forwarding.")

    # Send waitlist welcome email directly via Resend (reliable, instant)
    email_sent, msg_id = await send_waitlist_welcome_email(doc)
    if email_sent and database is not None:
        try:
            await database.beta_signups.update_one(
                {"id": doc["id"]},
                {"$set": {"welcome_email_sent": True, "welcome_email_id": msg_id}},
            )
        except Exception as e:
            logger.warning(f"Failed to update welcome_email_sent in MongoDB: {e}")

    # Atomically increment referrer count and trigger 5/20 milestone emails if reached
    if referred_by and database is not None:
        background_tasks.add_task(process_referral_milestone, database, referred_by)

    # Run team notification (once welcome email is sent) & Google Sheet backup in the background
    if email_sent and WAITLIST_NOTIFY_EMAIL:
        background_tasks.add_task(notify_team_waitlist_signup, doc, msg_id)
    if WEBHOOK_URL:
        background_tasks.add_task(forward_to_webhook, {
            "type": "beta_signup",
            "full_name": doc["name"],
            "referred_by": (doc["referred_by"] or ""),
            "email": doc["email"],
            "date": now,
            "referral_code": doc["referral_code"],
        })

    return ClaimResponse(
        id=doc["id"],
        name=doc["name"],
        email=doc["email"],
        referral_code=doc["referral_code"],
        referred_by=doc["referred_by"],
        wave=doc["wave"],
        created_at=doc["created_at"],
        email_sent=email_sent,
    )


@api_router.get("/referral/{code}")
async def validate_referral(code: str):
    database = get_db()
    if database is None:
        return {"valid": True, "code": code.strip().upper()}
    try:
        ref = await database.beta_signups.find_one({"referral_code": code.strip().upper()})
        return {"valid": bool(ref), "code": code.strip().upper()}
    except Exception as e:
        logger.warning(f"Referral validation DB query failed: {e}")
        return {"valid": True, "code": code.strip().upper()}


@api_router.post("/contact")
async def contact(input: ContactCreate):
    if not await verify_turnstile(input.turnstile_token):
        raise HTTPException(status_code=400, detail="Verification failed. Please try again.")

    database = get_db()
    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "id": secrets.token_hex(8),
        "name": input.name.strip(),
        "email": input.email.lower(),
        "topic": input.topic,
        "message": input.message.strip(),
        "created_at": now,
    }
    if database is not None:
        try:
            await database.contact_messages.insert_one(doc)
        except Exception as e:
            logger.error(f"Failed to persist contact message to MongoDB: {e}")
    else:
        logger.warning("MongoDB unavailable; contact message not saved to DB.")

    email_sent = False
    if CONTACT_NOTIFY_EMAIL:
        subject = f"New contact enquiry - {doc['topic']}"
        html = (
            '<table role="presentation" width="100%" style="max-width:600px">'
            '<tr><td style="padding:24px;font-family:Arial,sans-serif;color:#1c1917">'
            '<h2 style="margin:0 0 16px;font-size:20px">New enquiry from the Primal Origins website</h2>'
            f'<p style="margin:6px 0"><strong>Name:</strong> {escape(doc["name"])}</p>'
            f'<p style="margin:6px 0"><strong>Email:</strong> {escape(doc["email"])}</p>'
            f'<p style="margin:6px 0"><strong>Topic:</strong> {escape(str(doc["topic"]))}</p>'
            '<p style="margin:16px 0 6px"><strong>Message:</strong></p>'
            f'<p style="margin:0;white-space:pre-wrap;background:#f5f5f4;padding:14px;border-radius:8px">{escape(doc["message"])}</p>'
            '<p style="font-size:12px;color:#888;margin-top:24px">Sent by Primal Origins. '
            'We never ask for your password or card details by email.</p>'
            '</td></tr></table>'
        )
        try:
            await send_email(
                to=CONTACT_NOTIFY_EMAIL,
                subject=subject,
                html=html,
                reply_to=doc["email"],
            )
            email_sent = True
        except Exception as e:
            logger.error(f"Contact notification email failed: {e}")

    return {"success": True, "id": doc["id"], "email_sent": email_sent}


@api_router.post("/admin/send-test-emails")
async def send_test_emails(
    email: EmailStr = "teivian@gmail.com",
    name: str = "Teivian",
    wave: str = "wave_1",
    x_admin_key: Optional[str] = Header(default=None),
):
    if not ADMIN_TEST_KEY or not x_admin_key or not secrets.compare_digest(x_admin_key, ADMIN_TEST_KEY):
        raise HTTPException(status_code=403, detail="Forbidden")

    test_doc = {
        "name": name,
        "email": str(email),
        "referral_code": "ECHO-TEI-TEST01",
        "wave": wave,
    }
    w_ok, w_id = await send_waitlist_welcome_email(test_doc)
    p_ok, p_id = await send_milestone_email(test_doc, "professional")
    e_ok, e_id = await send_milestone_email(test_doc, "elite")
    return {
        "to": str(email),
        "wave": wave,
        "welcome": {"sent": w_ok, "id": w_id},
        "professional": {"sent": p_ok, "id": p_id},
        "elite": {"sent": e_ok, "id": e_id},
    }


app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def ensure_indexes():
    database = get_db()
    if database is None:
        return
    try:
        await database.beta_signups.create_index("email", unique=True)
        await database.beta_signups.create_index("referral_code", unique=True)
        logger.info("MongoDB indexes ensured on beta_signups.")
    except Exception as e:
        logger.warning(f"Could not ensure MongoDB indexes on startup: {e}")


@app.on_event("shutdown")
async def shutdown_db_client():
    if client:
        client.close()


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
