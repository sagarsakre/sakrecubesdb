#!/usr/bin/env python3
"""
Queue Manager & Worker for Sakrecubes Reel Ingestion:
Enqueues Instagram reel URLs with fast metadata discovery and processes them sequentially in the background.
Sends status updates directly to Telegram.
"""

import os
import sys
import json
import time
import sqlite3
import argparse
import subprocess
import urllib.request
import urllib.parse
import html
import re
import platform
import socket
from pathlib import Path
from datetime import datetime, timezone

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
except ImportError:
    boto3 = None
    Config = None
    ClientError = Exception

APP_DIR = Path(__file__).resolve().parent.parent
DB_PATH = APP_DIR / "data" / "queue.db"
ENV_FILE = APP_DIR / ".env"

# Load local .env if present
if ENV_FILE.exists():
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

def get_telegram_config():
    """Finds Telegram Bot Token and Owner Chat ID."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    owner_id = os.environ.get("TELEGRAM_OWNER_USER_ID", "541881114")

    # Check systemd credential directory if on Pi
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir and not token:
        token_path = Path(cred_dir) / "telegram-token"
        if token_path.exists():
            token = token_path.read_text().strip()

    # Fallback to /etc/sakrecubes-telegram/ if readable
    if not token:
        etc_token = Path("/etc/sakrecubes-telegram/telegram-token")
        if etc_token.exists():
            try:
                token = etc_token.read_text().strip()
            except PermissionError:
                pass

    return token, owner_id

def send_telegram(text: str, chat_id: str = None):
    token, default_chat_id = get_telegram_config()
    target_chat = chat_id or default_chat_id
    if not token or not target_chat:
        print(f"[Telegram Notice - not sent, missing token]: {text}", file=sys.stderr, flush=True)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False
    }).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status == 200
    except Exception as e:
        print(f"Failed to send Telegram message: {e}", file=sys.stderr, flush=True)
        return False

def get_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                shortcode TEXT NOT NULL,
                chat_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                error TEXT,
                result TEXT,
                caption TEXT,
                creator TEXT,
                reel_label TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status)")
        # Migrate table if columns missing
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(queue)").fetchall()}
        for col in ["caption", "creator", "reel_label"]:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE queue ADD COLUMN {col} TEXT")
    return conn

def fetch_reel_metadata(url: str):
    clean_url = re.sub(r"\?.*$", "", url).rstrip("/") + "/"
    m = re.search(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)", clean_url)
    shortcode = m.group(1) if m else "reel"

    caption = ""
    creator = ""
    try:
        oembed_url = f"https://www.instagram.com/api/v1/oembed/?url={clean_url}"
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            creator = data.get("author_name", "").strip()
            raw_title = data.get("title", "").strip()
            for line in raw_title.splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    caption = line
                    break
    except Exception as e:
        print(f"[queue_manager] oembed lookup notice for {shortcode}: {e}", file=sys.stderr, flush=True)

    if caption and len(caption) > 70:
        caption = caption[:67] + "..."

    if caption and creator:
        reel_label = f"{caption} | Reel by @{creator}"
    elif creator:
        reel_label = f"Reel by @{creator}"
    elif caption:
        reel_label = caption
    else:
        reel_label = f"Reel {shortcode}"

    return {
        "shortcode": shortcode,
        "url": clean_url,
        "caption": caption,
        "creator": creator,
        "reel_label": reel_label,
    }

def enqueue(url: str, chat_id: str = None):
    conn = get_db()
    meta = fetch_reel_metadata(url)
    shortcode = meta["shortcode"]
    clean_url = meta["url"]
    caption = meta["caption"]
    creator = meta["creator"]
    reel_label = meta["reel_label"]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, status, reel_label FROM queue WHERE shortcode = ? AND status IN ('pending', 'processing')",
            (shortcode,)
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                "SELECT COUNT(*) FROM queue WHERE status IN ('pending', 'processing') AND id <= ?",
                (existing[0],)
            )
            pos = cur.fetchone()[0]
            return {
                "status": "already_queued",
                "job_id": existing[0],
                "shortcode": shortcode,
                "url": clean_url,
                "caption": caption,
                "creator": creator,
                "reel_label": existing[2] or reel_label,
                "position": pos
            }

        cur.execute(
            """INSERT INTO queue (url, shortcode, chat_id, status, created_at, caption, creator, reel_label)
               VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)""",
            (clean_url, shortcode, chat_id, now_iso, caption, creator, reel_label)
        )
        job_id = cur.lastrowid

        cur.execute(
            "SELECT COUNT(*) FROM queue WHERE status IN ('pending', 'processing') AND id <= ?",
            (job_id,)
        )
        position = cur.fetchone()[0]

    return {
        "status": "queued",
        "job_id": job_id,
        "shortcode": shortcode,
        "url": clean_url,
        "caption": caption,
        "creator": creator,
        "reel_label": reel_label,
        "position": position
    }


# ============================================================================
# DISTRIBUTED R2 QUEUE & ATOMIC LOCKING (If-None-Match: *)
# ============================================================================
R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.environ.get("R2_BUCKET", "sakrecubesdb-assets")

QUEUE_INDEX_KEY = "data/ingest_queue.json"
QUEUE_JOBS_PREFIX = "data/queue/jobs/"
QUEUE_LOCKS_PREFIX = "data/queue/locks/"
QUEUE_WORKERS_PREFIX = "data/queue/workers/"
LEASE_SECONDS = 600  # 10 min lease per job


def get_r2_s3():
    if not (boto3 and R2_ENDPOINT and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY):
        return None
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        config=Config(signature_version="s3v4", max_pool_connections=10),
        region_name="auto"
    )


def get_default_worker_identity():
    sys_name = platform.system().lower()
    role = "laptop" if sys_name == "darwin" else "pi"
    host = socket.gethostname().split(".")[0].lower()
    clean_host = re.sub(r"[^a-z0-9_-]+", "-", host).strip("-") or role
    return clean_host, role


def r2_get_json(s3, key: str, default=None):
    try:
        res = s3.get_object(Bucket=R2_BUCKET, Key=key)
        return json.loads(res["Body"].read().decode("utf-8"))
    except Exception:
        return default


def r2_put_json(s3, key: str, obj):
    s3.put_object(
        Bucket=R2_BUCKET,
        Key=key,
        Body=json.dumps(obj, indent=2).encode("utf-8"),
        ContentType="application/json"
    )


def update_worker_heartbeat(s3, worker_id: str, worker_role: str, busy: bool = False):
    if not s3:
        return
    now_ts = time.time()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "id": worker_id,
        "role": worker_role,
        "busy": busy,
        "last_seen": now_ts,
        "last_seen_iso": now_iso
    }
    try:
        r2_put_json(s3, f"{QUEUE_WORKERS_PREFIX}{worker_id}.json", payload)
    except Exception as e:
        print(f"[R2 Heartbeat] warn: {e}", file=sys.stderr, flush=True)


def has_active_laptop(s3) -> bool:
    if not s3:
        return False
    now_ts = time.time()
    try:
        resp = s3.list_objects_v2(Bucket=R2_BUCKET, Prefix=QUEUE_WORKERS_PREFIX)
        for obj in resp.get("Contents", []):
            w = r2_get_json(s3, obj["Key"])
            if w and w.get("role") == "laptop":
                if (now_ts - float(w.get("last_seen", 0))) < 45:
                    return True
    except Exception:
        pass
    return False


def sync_queue_index(s3, updated_job: dict = None):
    """Rebuild/update data/ingest_queue.json (recent 50 jobs) for fast PWA reads."""
    if not s3:
        return
    try:
        index_list = r2_get_json(s3, QUEUE_INDEX_KEY, [])
        if not isinstance(index_list, list):
            index_list = []

        if updated_job:
            summary = {
                "id": updated_job["id"],
                "url": updated_job.get("url", ""),
                "shortcode": updated_job.get("shortcode", ""),
                "title": updated_job.get("title") or updated_job.get("reel_label") or updated_job.get("shortcode", ""),
                "source": updated_job.get("source", "portal"),
                "target": updated_job.get("target", "auto"),
                "status": updated_job.get("status", "queued"),
                "step": updated_job.get("step", "Queued"),
                "progress_pct": updated_job.get("progress_pct", 0),
                "worker": updated_job.get("worker"),
                "worker_role": updated_job.get("worker_role"),
                "size": updated_job.get("size", ""),
                "shots_count": updated_job.get("shots_count", ""),
                "type": updated_job.get("type", ""),
                "error": updated_job.get("error", ""),
                "log_tail": updated_job.get("log_tail", []),
                "created_at": updated_job.get("created_at", ""),
                "updated_at": updated_job.get("updated_at", "")
            }
            index_list = [j for j in index_list if j.get("id") != summary["id"]]
            index_list.insert(0, summary)

        index_list.sort(key=lambda j: j.get("created_at", ""), reverse=True)
        index_list = index_list[:50]
        r2_put_json(s3, QUEUE_INDEX_KEY, index_list)
    except Exception as e:
        print(f"[R2 Index] warn: {e}", file=sys.stderr, flush=True)


def try_claim_r2_job(s3, job_id: str, worker_id: str, worker_role: str) -> bool:
    """Atomically claim job_id using S3 Conditional Put (IfNoneMatch='*')."""
    lock_key = f"{QUEUE_LOCKS_PREFIX}{job_id}.lock"
    now_ts = time.time()
    lock_body = json.dumps({
        "worker": worker_id,
        "role": worker_role,
        "claimed_at": now_ts,
        "lease_until": now_ts + LEASE_SECONDS
    }).encode("utf-8")

    try:
        s3.put_object(
            Bucket=R2_BUCKET,
            Key=lock_key,
            Body=lock_body,
            ContentType="application/json",
            IfNoneMatch="*"
        )
        return True
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code not in ("PreconditionFailed", "412", "ConditionalRequestConflict"):
            print(f"[R2 Lock] Unexpected error for {job_id}: {e}", file=sys.stderr, flush=True)
            return False

        # Lock already exists: check if lease expired (crash/sleep recovery)
        try:
            head = s3.get_object(Bucket=R2_BUCKET, Key=lock_key)
            etag = head.get("ETag")
            existing_lock = json.loads(head["Body"].read().decode("utf-8"))
            if float(existing_lock.get("lease_until", 0)) < now_ts:
                s3.put_object(
                    Bucket=R2_BUCKET,
                    Key=lock_key,
                    Body=lock_body,
                    ContentType="application/json",
                    IfMatch=etag
                )
                print(f"♻️ Reclaimed expired lock for {job_id} from {existing_lock.get('worker')}", flush=True)
                return True
        except Exception:
            pass
        return False


def renew_r2_lock(s3, job_id: str, worker_id: str, worker_role: str):
    lock_key = f"{QUEUE_LOCKS_PREFIX}{job_id}.lock"
    now_ts = time.time()
    try:
        r2_put_json(s3, lock_key, {
            "worker": worker_id,
            "role": worker_role,
            "claimed_at": now_ts,
            "lease_until": now_ts + LEASE_SECONDS
        })
    except Exception:
        pass


def release_r2_lock(s3, job_id: str):
    try:
        s3.delete_object(Bucket=R2_BUCKET, Key=f"{QUEUE_LOCKS_PREFIX}{job_id}.lock")
    except Exception:
        pass


def parse_ingest_progress(line: str, cur_step: str, cur_pct: int):
    s = line.strip()
    if "Step 0/5" in s:
        return "Step 0/5: Downloading media...", 10
    if "Step 1/5" in s:
        return "Step 1/5: Detecting scene cuts...", 25
    if "Step 2/5" in s:
        return "Step 2/5: Optimizing video & thumbnail...", 45
    if "Step 3/5" in s:
        return "Step 3/5: Generating clips...", 60
    if "Step 4/5" in s or "Uploading carousel assets" in s:
        return "Step 4/5: Uploading to Cloudflare R2...", 80
    if "Step 5/5" in s:
        return "Step 5/5: Updating Master Catalog...", 92
    if "Processing Carousel" in s or "Processing Photo" in s:
        return "Downloading carousel slides...", 35
    m_clip = re.search(r"\[(\d+)/(\d+)\]", s)
    if m_clip and ("->" in s or "Synced to R2" in s or "Saved slide_" in s):
        a, b = int(m_clip.group(1)), max(1, int(m_clip.group(2)))
        base = 78 if "Synced to R2" in s else 58
        span = 14 if "Synced to R2" in s else 18
        pct = min(95, base + int((a / b) * span))
        return f"{cur_step.split('(')[0].strip()} ({a}/{b})", pct
    return cur_step, cur_pct


def mirror_telegram_job_to_r2(res_obj: dict):
    s3 = get_r2_s3()
    if not s3 or not res_obj or res_obj.get("status") != "queued":
        return
    job_id = f"tg_{res_obj['job_id']}_{res_obj['shortcode']}"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    job_doc = {
        "id": job_id,
        "sqlite_job_id": res_obj["job_id"],
        "url": res_obj["url"],
        "shortcode": res_obj["shortcode"],
        "title": res_obj.get("reel_label") or res_obj["shortcode"],
        "source": "telegram",
        "target": "auto",
        "status": "queued",
        "step": "Queued (Telegram)",
        "progress_pct": 0,
        "log_tail": [],
        "created_at": now_iso,
        "updated_at": now_iso
    }
    try:
        r2_put_json(s3, f"{QUEUE_JOBS_PREFIX}{job_id}.json", job_doc)
        sync_queue_index(s3, job_doc)
    except Exception as e:
        print(f"[R2 Mirror] warn: {e}", file=sys.stderr, flush=True)


def run_r2_job(s3, job_doc: dict, worker_id: str, worker_role: str):
    job_id = job_doc["id"]
    url = job_doc["url"]
    clean_url = re.sub(r"\?.*$", "", url).rstrip("/") + "/"
    shortcode = job_doc.get("shortcode", "")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    job_doc["status"] = "processing"
    job_doc["worker"] = worker_id
    job_doc["worker_role"] = worker_role
    job_doc["step"] = f"Claimed by {worker_id}..."
    job_doc["progress_pct"] = 5
    job_doc["updated_at"] = now_iso
    r2_put_json(s3, f"{QUEUE_JOBS_PREFIX}{job_id}.json", job_doc)
    sync_queue_index(s3, job_doc)
    update_worker_heartbeat(s3, worker_id, worker_role, busy=True)

    print(f"\n[Worker:{worker_id}] 🎬 Starting R2 Job {job_id}: {clean_url}", flush=True)
    ingest_script = APP_DIR / "scripts" / "ingest_reel.py"
    cmd = [sys.executable, str(ingest_script), clean_url, "--clean"]

    log_lines = []
    cur_step = "Starting ingestion..."
    cur_pct = 5
    last_push_ts = time.time()
    last_lease_ts = time.time()

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\n")
            print(line, flush=True)
            if line.strip():
                log_lines.append(line.strip())
                if len(log_lines) > 15:
                    log_lines = log_lines[-15:]
            cur_step, cur_pct = parse_ingest_progress(line, cur_step, cur_pct)

            now_ts = time.time()
            if (now_ts - last_push_ts) >= 2.5:
                job_doc["step"] = cur_step
                job_doc["progress_pct"] = cur_pct
                job_doc["log_tail"] = log_lines
                job_doc["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                r2_put_json(s3, f"{QUEUE_JOBS_PREFIX}{job_id}.json", job_doc)
                sync_queue_index(s3, job_doc)
                last_push_ts = now_ts

            if (now_ts - last_lease_ts) >= 60:
                renew_r2_lock(s3, job_id, worker_id, worker_role)
                update_worker_heartbeat(s3, worker_id, worker_role, busy=True)
                last_lease_ts = now_ts

        rc = proc.wait()
        finished_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        full_out = "\n".join(log_lines)

        if rc == 0:
            result_json = "{}"
            start = full_out.find('{\n  "status": "success"')
            if start == -1:
                start = full_out.find('{"status": "success"')
            if start != -1:
                end = full_out.rfind("}") + 1
                try:
                    result_json = full_out[start:end]
                except Exception:
                    pass
            try:
                res_obj = json.loads(result_json)
            except Exception:
                res_obj = {}

            job_doc["status"] = "completed"
            job_doc["step"] = "Completed"
            job_doc["progress_pct"] = 100
            job_doc["title"] = res_obj.get("title") or job_doc.get("title") or shortcode
            job_doc["size"] = res_obj.get("total_size", "")
            job_doc["shots_count"] = res_obj.get("shots_count", "")
            job_doc["type"] = res_obj.get("type", "reel")
            job_doc["log_tail"] = log_lines
            job_doc["updated_at"] = finished_iso
            r2_put_json(s3, f"{QUEUE_JOBS_PREFIX}{job_id}.json", job_doc)
            sync_queue_index(s3, job_doc)

            # Update local SQLite if mirrored from Telegram
            if job_doc.get("sqlite_job_id"):
                try:
                    conn = get_db()
                    with conn:
                        conn.execute(
                            "UPDATE queue SET status='completed', finished_at=?, result=? WHERE id=?",
                            (finished_iso, result_json, job_doc["sqlite_job_id"])
                        )
                    conn.close()
                except Exception:
                    pass

            # Only send Telegram notification if submitted from Telegram (never for Portal!)
            if job_doc.get("source") == "telegram":
                post_type = job_doc["type"] or "reel"
                unit_lbl = "photos" if post_type in ("carousel", "photo") else "shots"
                msg_lines = [
                    f"🟢 {post_type.title()} ingestion finished ({worker_id}).",
                    f'{post_type.title()}: <a href="{clean_url}">{html.escape(str(job_doc["title"])[:70])}</a>',
                    f"Link: {clean_url}"
                ]
                if job_doc["size"] and job_doc["shots_count"]:
                    msg_lines.append(f"📦 Size: {job_doc['size']} ({job_doc['shots_count']} {unit_lbl})")
                msg_lines.append("\n⚡ Available on your Trip Board & Library Manager!")
                send_telegram("\n".join(msg_lines))

            print(f"[Worker:{worker_id}] ✅ R2 Job {job_id} completed.", flush=True)
        else:
            err_tail = " | ".join(log_lines[-3:]) if log_lines else f"Exit code {rc}"
            job_doc["status"] = "failed"
            job_doc["step"] = "Failed"
            job_doc["error"] = err_tail[:300]
            job_doc["log_tail"] = log_lines
            job_doc["updated_at"] = finished_iso
            r2_put_json(s3, f"{QUEUE_JOBS_PREFIX}{job_id}.json", job_doc)
            sync_queue_index(s3, job_doc)

            if job_doc.get("sqlite_job_id"):
                try:
                    conn = get_db()
                    with conn:
                        conn.execute(
                            "UPDATE queue SET status='failed', finished_at=?, error=? WHERE id=?",
                            (finished_iso, err_tail[:300], job_doc["sqlite_job_id"])
                        )
                    conn.close()
                except Exception:
                    pass

            if job_doc.get("source") == "telegram":
                send_telegram(
                    f"🔴 Reel ingestion failed ({worker_id}).\n"
                    f"Link: {clean_url}\n"
                    f"⚠️ Error: <code>{html.escape(err_tail[:200])}</code>"
                )
            print(f"[Worker:{worker_id}] ❌ R2 Job {job_id} failed.", flush=True)
    finally:
        release_r2_lock(s3, job_id)
        update_worker_heartbeat(s3, worker_id, worker_role, busy=False)


def process_one_r2_job(s3, worker_id: str, worker_role: str) -> bool:
    if not s3:
        return False
    index_list = r2_get_json(s3, QUEUE_INDEX_KEY, [])
    if not isinstance(index_list, list):
        return False

    queued_jobs = [j for j in index_list if j.get("status") == "queued"]
    if not queued_jobs:
        return False

    # Process oldest queued job first (FIFO)
    queued_jobs.sort(key=lambda j: j.get("created_at", ""))
    laptop_online = has_active_laptop(s3) if worker_role == "pi" else False

    for summary in queued_jobs:
        target = summary.get("target", "auto")
        if target == "laptop" and worker_role != "laptop":
            continue
        if target == "pi" and worker_role != "pi":
            continue
        if target == "auto" and worker_role == "pi" and laptop_online:
            continue  # Let an active Laptop handle 'auto' jobs first

        job_id = summary["id"]
        if try_claim_r2_job(s3, job_id, worker_id, worker_role):
            full_doc = r2_get_json(s3, f"{QUEUE_JOBS_PREFIX}{job_id}.json", summary)
            if full_doc.get("status") != "queued":
                release_r2_lock(s3, job_id)
                continue
            run_r2_job(s3, full_doc, worker_id, worker_role)
            return True
    return False

def process_one_job():
    conn = get_db()
    with conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, url, shortcode, chat_id, caption, creator, reel_label FROM queue WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
        )
        job = cur.fetchone()
        if not job:
            return False

        job_id, url, shortcode, chat_id, caption, creator, reel_label = job
        started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur.execute(
            "UPDATE queue SET status = 'processing', started_at = ? WHERE id = ?",
            (started_iso, job_id)
        )

    clean_url = re.sub(r"\?.*$", "", url).rstrip("/") + "/"
    print(f"\n[Worker] 🎬 Starting Job #{job_id}: {shortcode} ({clean_url})", flush=True)
    ingest_script = APP_DIR / "scripts" / "ingest_reel.py"
    cmd = [sys.executable, str(ingest_script), clean_url, "--clean"]

    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        finished_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        if proc.returncode == 0:
            result_json = "{}"
            for line in proc.stdout.splitlines():
                if "SUCCESS:" in line or '"status": "success"' in line:
                    try:
                        start = proc.stdout.find('{\n  "status": "success"')
                        if start != -1:
                            end = proc.stdout.rfind('}') + 1
                            result_json = proc.stdout[start:end]
                    except Exception:
                        pass
                    break

            try:
                res_obj = json.loads(result_json)
                title = res_obj.get("title", shortcode)
                size_str = res_obj.get("total_size", "")
                shots = res_obj.get("shots_count", "")
                post_type = res_obj.get("type", "reel")
            except Exception:
                title = shortcode
                size_str = ""
                shots = ""
                post_type = "reel"

            with conn:
                conn.execute(
                    "UPDATE queue SET status = 'completed', finished_at = ?, result = ? WHERE id = ?",
                    (finished_iso, result_json, job_id)
                )

            final_label = reel_label
            if not final_label or final_label.startswith("Reel "):
                if creator:
                    final_label = f"{title[:70]} | {post_type.title()} by @{creator}"
                else:
                    final_label = title[:70]
            escaped_label = html.escape(final_label)

            # Send Telegram success notification matching the requested format
            unit_lbl = "photos" if post_type in ("carousel", "photo") else "shots"
            msg_lines = [
                f"🟢 {post_type.title()} ingestion finished on the Pi.",
                f'{post_type.title()}: <a href="{clean_url}">{escaped_label}</a>',
                f"Link: {clean_url}"
            ]
            if size_str and shots:
                msg_lines.append(f"📦 Size: {size_str} ({shots} {unit_lbl})")
            elif size_str:
                msg_lines.append(f"📦 Size: {size_str}")
            msg_lines.append("\n⚡ Available on your Trip Board & Library Manager!")
            msg = "\n".join(msg_lines)

            send_telegram(msg, chat_id)
            print(f"[Worker] ✅ Job #{job_id} completed successfully.", flush=True)
        else:
            err_msg = proc.stdout[-500:] if proc.stdout else "Unknown error"
            with conn:
                conn.execute(
                    "UPDATE queue SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
                    (finished_iso, err_msg, job_id)
                )
            final_label = reel_label or f"Reel {shortcode}"
            escaped_label = html.escape(final_label)
            escaped_err = html.escape(err_msg[:200])
            full_out = (proc.stdout or "").lower()
            is_cookie_err = any(k in full_out for k in (
                "ig_cookie_auth_required",
                "no video formats found",
                "login required",
                "challenge_required",
                "cookies",
                "401",
                "403",
                "rate-limit",
            ))
            cookie_help = ""
            if is_cookie_err:
                cookie_help = (
                    "\n\n🍪 <b>Instagram Cookies Expired or Missing</b>\n"
                    "To refresh from your Mac:\n"
                    "1. Open Chrome on your Mac and make sure you're logged into Instagram.\n"
                    "2. Run this command in Terminal:\n"
                    "<code>curl -fsSL https://raw.githubusercontent.com/sagarsakre/sakrecubesdb/main/scripts/sync_ig_cookies.sh | bash</code>\n"
                    "3. Re-send the Instagram link here!"
                )
            fail_msg = (
                f"🔴 Reel ingestion failed on the Pi.\n"
                f'Reel: <a href="{clean_url}">{escaped_label}</a>\n'
                f"Link: {clean_url}\n"
                f"⚠️ Error: <code>{escaped_err}</code>"
                f"{cookie_help}"
            )
            send_telegram(fail_msg, chat_id)
            print(f"[Worker] ❌ Job #{job_id} failed with exit code {proc.returncode}.", flush=True)

    except Exception as exc:
        finished_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with conn:
            conn.execute(
                "UPDATE queue SET status = 'failed', finished_at = ?, error = ? WHERE id = ?",
                (finished_iso, str(exc), job_id)
            )
        final_label = reel_label or f"Reel {shortcode}"
        escaped_label = html.escape(final_label)
        escaped_exc = html.escape(str(exc)[:200])
        fail_msg = (
            f"🔴 Reel ingestion failed on the Pi.\n"
            f'Reel: <a href="{clean_url}">{escaped_label}</a>\n'
            f"Link: {clean_url}\n"
            f"⚠️ Error: <code>{escaped_exc}</code>"
        )
        send_telegram(fail_msg, chat_id)
        print(f"[Worker] 💥 Job #{job_id} encountered exception: {exc}", flush=True)

    return True

def run_worker(worker_name: str = None, worker_role: str = None):
    default_id, default_role = get_default_worker_identity()
    worker_id = worker_name or default_id
    role = worker_role or default_role
    s3 = get_r2_s3()

    print("=" * 60, flush=True)
    print(f"🚀 Sakrecubes Ingestion Worker started: {worker_id} (role={role})", flush=True)
    print(f"📁 Database: {DB_PATH}", flush=True)
    print(f"☁️ R2 Queue: {'ENABLED' if s3 else 'DISABLED (SQLite only)'}", flush=True)
    print("=" * 60, flush=True)

    # Recover any legacy local SQLite jobs interrupted mid-processing
    conn = get_db()
    with conn:
        cur = conn.execute("UPDATE queue SET status = 'pending', started_at = NULL WHERE status = 'processing'")
        if cur.rowcount > 0:
            print(f"♻️ Reset {cur.rowcount} interrupted SQLite job(s) back to 'pending'.", flush=True)
    conn.close()

    last_hb = 0.0
    while True:
        now_ts = time.time()
        if s3 and (now_ts - last_hb) >= 20:
            update_worker_heartbeat(s3, worker_id, role, busy=False)
            last_hb = now_ts

        had_r2_work = process_one_r2_job(s3, worker_id, role) if s3 else False
        if had_r2_work:
            continue

        # Legacy local SQLite fallback (Pi local-only or offline jobs)
        had_local_work = process_one_job() if role == "pi" else False
        if not had_local_work:
            time.sleep(8)

def list_status():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, shortcode, status, reel_label, created_at, started_at, finished_at FROM queue ORDER BY id DESC LIMIT 15")
    rows = cur.fetchall()
    print(f"📊 Queue Status ({len(rows)} recent jobs):")
    for r in rows:
        label = r[3] or r[1]
        print(f"  #{r[0]:03d} [{r[2].upper():<10}] {label[:50]} (Created: {r[4]})")

def main():
    parser = argparse.ArgumentParser(description="Sakrecubes Reel Queue Manager")
    subparsers = parser.add_subparsers(dest="command")

    # enqueue
    p_enqueue = subparsers.add_parser("enqueue", help="Add a reel to queue")
    p_enqueue.add_argument("url", help="Instagram reel URL")
    p_enqueue.add_argument("--chat-id", help="Telegram chat ID for updates")

    # worker
    p_worker = subparsers.add_parser("worker", help="Run background queue processing daemon")
    p_worker.add_argument("--worker-name", help="Unique worker name (defaults to hostname)")
    p_worker.add_argument("--worker-role", choices=["laptop", "pi"], help="Worker priority role (laptop or pi)")

    # status
    subparsers.add_parser("status", help="Print recent queue status")

    args = parser.parse_args()

    if args.command == "enqueue":
        res = enqueue(args.url, args.chat_id)
        mirror_telegram_job_to_r2(res)
        print(json.dumps(res))
    elif args.command == "worker":
        run_worker(args.worker_name, args.worker_role)
    elif args.command == "status":
        list_status()
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
