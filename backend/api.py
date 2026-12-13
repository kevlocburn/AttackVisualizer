from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from typing import List, Optional
import psycopg2
from psycopg2 import pool
import os
from dotenv import load_dotenv
from fastapi.middleware.cors import CORSMiddleware
import asyncio
import threading
import time
from contextlib import asynccontextmanager

# Load environment variables from .env
load_dotenv()

# Database connection parameters
DB_CONFIG = {
    "dbname": os.getenv("POSTGRES_DB"),
    "user": os.getenv("POSTGRES_USER"),
    "password": os.getenv("POSTGRES_PASSWORD"),
    "host": "timescaledb",
    "port": 5432,
}

# Create a connection pool (adjust minconn and maxconn as needed)
db_pool = pool.ThreadedConnectionPool(minconn=1, maxconn=10, **DB_CONFIG)

# Last 100 attacks, at most 2 per city. Ranking only the newest rows (via idx_timestamp)
# keeps this ~100x cheaper than ranking the whole table, which grows every day.
MAP_LOGS_QUERY = """
    WITH recent AS (
        SELECT ip_address, timestamp, port, city, region, country, latitude, longitude
        FROM failed_logins
        WHERE city IS NOT NULL
        ORDER BY timestamp DESC
        LIMIT 5000
    ),
    ranked AS (
        SELECT *, ROW_NUMBER() OVER (PARTITION BY city ORDER BY timestamp DESC) AS rank
        FROM recent
    )
    SELECT ip_address, timestamp, port, city, region, country, latitude, longitude
    FROM ranked
    WHERE rank <= 2
    ORDER BY timestamp DESC
    LIMIT 100;
"""

MAP_POLL_SECONDS = 5
SEND_TIMEOUT_SECONDS = 5


def fetch_map_logs() -> List[dict]:
    """Run MAP_LOGS_QUERY (blocking: call it from a thread in async code)."""
    conn = db_pool.getconn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(MAP_LOGS_QUERY)
            rows = cursor.fetchall()
        return [
            {
                "ip_address": row[0],
                "timestamp": row[1].strftime("%Y-%m-%d %H:%M:%S"),
                "port": row[2],
                "city": row[3],
                "region": row[4],
                "country": row[5],
                "latitude": row[6],
                "longitude": row[7],
            }
            for row in rows
        ]
    finally:
        db_pool.putconn(conn)


async def broadcast_map_logs():
    """One loop for all WebSocket clients: query only while someone is connected and
    push only when there is something new. Never one query loop per client."""
    last_sent = None
    while True:
        if manager.active_connections:
            try:
                logs = await asyncio.to_thread(fetch_map_logs)
                if logs and logs[0]["timestamp"] != last_sent:
                    manager.latest = {"type": "logs", "data": logs}
                    last_sent = logs[0]["timestamp"]
                    await manager.send_data(manager.latest)
            except Exception as e:
                print(f"Map log broadcast error: {e}")
        await asyncio.sleep(MAP_POLL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(broadcast_map_logs())
    yield
    task.cancel()


# FastAPI instance
app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000", 
        "https://hack.kevinlockburner.com",
        # kevinlockburner.com shows the live count from /logs/count/.
        "https://kevinlockburner.com",
        "https://www.kevinlockburner.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Pydantic model
class AttackLog(BaseModel):
    ip_address: str
    timestamp: str  # Ensure this is a string
    port: int
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None

# WebSocket connection manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []
        self.latest: Optional[dict] = None  # last payload broadcast, sent to new clients

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def send_data(self, data: dict):
        to_remove = []
        for connection in list(self.active_connections):
            try:
                await asyncio.wait_for(connection.send_json(data), SEND_TIMEOUT_SECONDS)
            except Exception as e:
                print(f"Error sending data to client: {e!r}")
                to_remove.append(connection)
        # Remove disconnected clients
        for connection in to_remove:
            self.disconnect(connection)

manager = ConnectionManager()

@app.get("/")
def read_root():
    """Root endpoint."""
    return {"message": "Welcome to the Server Attack Map API"}

# The scraper adds rows every 10 minutes, so the whole-table aggregates below can be
# cached instead of recomputed per request (the homepage polls the count every 30s per
# open tab; each chart query takes ~0.5-1s on the 1-CPU droplet).
COUNT_TTL_SECONDS = 60
CHART_TTL_SECONDS = 300

_cache: dict = {}
_cache_lock = threading.Lock()


def cached(key, ttl: float, compute):
    """Return compute()'s value, reusing it for ttl seconds. Only one refresh runs at a
    time, so a burst of requests on a cold cache runs the query once, not once each.
    Errors are not cached."""
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        value = compute()
        _cache[key] = (time.monotonic(), value)
        return value


def query_all(sql: str, params=None) -> list:
    conn = db_pool.getconn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()
    finally:
        db_pool.putconn(conn)


@app.get("/logs/", response_model=List[AttackLog])
def read_logs(
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=10000),
):
    """Fetch the newest logs, a page at a time (it used to return the whole table)."""
    try:
        rows = query_all("""
            SELECT ip_address, timestamp, port, city, region, country, latitude, longitude
            FROM failed_logins
            ORDER BY timestamp DESC
            LIMIT %s OFFSET %s;
        """, (limit, offset))
        return [
            AttackLog(
                ip_address=row[0],
                timestamp=row[1].strftime("%Y-%m-%d %H:%M:%S"),
                port=row[2],
                city=row[3],
                region=row[4],
                country=row[5],
                latitude=row[6],
                longitude=row[7],
            )
            for row in rows
        ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching logs: {e}")

@app.get("/maplogs/", response_model=List[AttackLog])
def read_map_logs():
    """Fetch last 100 logs with max 2 repeating cities."""
    try:
        return [AttackLog(**log) for log in fetch_map_logs()]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching map logs: {e}")

@app.get("/charts/top-countries/")
def top_attack_sources(limit: int = Query(10, ge=1, le=50)):
    """Fetch top attack sources by country."""
    def compute():
        rows = query_all("""
            SELECT country, COUNT(*) AS count
            FROM failed_logins
            GROUP BY country
            ORDER BY count DESC
            LIMIT %s;
        """, (limit,))
        return [{"country": row[0] or "Unknown", "count": row[1]} for row in rows]
    try:
        return cached(("top-countries", limit), CHART_TTL_SECONDS, compute)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching top attack sources: {e}")

@app.get("/charts/attack-trends/")
def attack_trends():
    """Fetch attack trends over time."""
    def compute():
        rows = query_all("""
            SELECT DATE(timestamp) AS attack_date, COUNT(*) AS count
            FROM failed_logins
            GROUP BY attack_date
            ORDER BY attack_date;
        """)
        return [{"date": str(row[0]), "count": row[1]} for row in rows]
    try:
        return cached("attack-trends", CHART_TTL_SECONDS, compute)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching attack trends: {e}")

@app.get("/charts/time-of-day/")
def attack_distribution_by_time():
    """Fetch attack distribution by time of day."""
    def compute():
        rows = query_all("""
            SELECT EXTRACT(HOUR FROM timestamp) AS hour, COUNT(*) AS count
            FROM failed_logins
            GROUP BY hour
            ORDER BY hour;
        """)
        # Fill missing hours with 0 counts
        hour_data = {int(row[0]): row[1] for row in rows}
        return [{"hour": f"{hour}:00 - {hour + 1}:00", "count": hour_data.get(hour, 0)} for hour in range(24)]
    try:
        return cached("time-of-day", CHART_TTL_SECONDS, compute)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching time of day distribution: {e}")

@app.get("/logs/count/")
def get_log_count():
    """Get the total number of log entries."""
    def compute():
        return {"count": query_all("SELECT COUNT(*) FROM failed_logins;")[0][0]}
    try:
        return cached("count", COUNT_TTL_SECONDS, compute)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching log count: {e}")

@app.post("/logs/")
def create_log(log: AttackLog):
    """Insert a new log into the database."""
    conn = db_pool.getconn()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO failed_logins (ip_address, timestamp, port, city, region, country, latitude, longitude)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            log.ip_address,
            log.timestamp,
            log.port,
            log.city,
            log.region,
            log.country,
            log.latitude,
            log.longitude,
        ))
        conn.commit()
        cursor.close()
        return {"message": "Log added successfully", "log": log}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error inserting log: {e}")
    finally:
        db_pool.putconn(conn)

@app.websocket("/ws/maplogs")
async def websocket_endpoint(websocket: WebSocket):
    """
    WebSocket endpoint for real-time map logs. Data comes from broadcast_map_logs();
    this handler only registers the client and waits for it to go away.
    """
    await manager.connect(websocket)
    try:
        if manager.latest:
            await websocket.send_json(manager.latest)
        # Clients never send anything; this just notices the disconnect.
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"WebSocket error from {websocket.client}: {e!r}")
    finally:
        manager.disconnect(websocket)
