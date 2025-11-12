"""TailorAI v2 — Professional measurement system backend.

FastAPI application for real-time body measurement capture using:
- Camera calibration (1.5m distance)
- 33 MediaPipe landmarks
- Multi-angle capture (front, side, back)
- 20+ professional tailoring measurements
"""

import os
import json
import uuid
from datetime import datetime
from typing import Optional
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException, Request, Form
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles

from models import pose as pose_model
from models.calibration import CameraCalibration
from models.measurements import TailorMeasurementExtractor
from utils import preprocess


# Initialize FastAPI app
app = FastAPI(
    title="TailorAI v2",
    description="Professional tailor shop measurement system",
    version="2.0.0",
)

# Directory setup
BASE_DIR = os.path.dirname(__file__)
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "data")
CUSTOMERS_DIR = os.path.join(DATA_DIR, "customers")

for directory in [UPLOAD_DIR, STATIC_DIR, DATA_DIR, CUSTOMERS_DIR]:
    os.makedirs(directory, exist_ok=True)

# Mount static files
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Global session storage (in-memory for now, use Redis in production)
SESSIONS = {}


@app.get("/")
def root():
    """Health check endpoint."""
    return {"status": "ok", "message": "TailorAI v2 backend is running", "version": "2.0.0"}


@app.post("/calibrate/setup")
async def calibrate_setup(image: UploadFile = File(...), known_height_cm: float = Form(...)):
    """Calibrate camera using person's height in 1.5m distance.

    Args:
        image: Person standing 1.5m from camera
        known_height_cm: Person's actual height in cm

    Returns:
        Calibration data with cm_per_pixel conversion factor
    """
    try:
        image_bytes = await image.read()
        landmarks = pose_model.extract_pose_from_image(image_bytes)

        if not landmarks.get("landmarks"):
            raise HTTPException(status_code=400, detail="Could not detect pose in image")

        # Perform calibration
        calibration = CameraCalibration(known_distance_m=1.5)
        calib_data = calibration.calibrate_from_height(
            landmarks["landmarks"],
            known_height_cm=known_height_cm,
        )

        if "error" in calib_data:
            raise HTTPException(status_code=400, detail=calib_data["error"])

        # Store calibration in session
        session_id = str(uuid.uuid4())
        SESSIONS[session_id] = {
            "calibration": calib_data,
            "angles": {},
        }

        return JSONResponse({
            "status": "ok",
            "session_id": session_id,
            "calibration": calib_data,
        })

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/capture/angle")
async def capture_angle(
    image: UploadFile = File(...),
    session_id: str = Form(...),
    angle_type: str = Form(...),
):
    """Capture a single angle view for measurement.

    Args:
        image: Photo from specified angle
        session_id: Session from calibration
        angle_type: "front", "side", or "back"

    Returns:
        Landmarks and preliminary measurements for this angle
    """
    if not session_id or session_id not in SESSIONS:
        raise HTTPException(status_code=400, detail="Invalid session_id. Run calibration first.")

    if not angle_type or angle_type not in ["front", "side", "back"]:
        raise HTTPException(status_code=400, detail="angle_type must be 'front', 'side', or 'back'")

    try:
        image_bytes = await image.read()
        landmarks = pose_model.extract_pose_from_image(image_bytes)

        if not landmarks or not landmarks.get("landmarks"):
            raise HTTPException(status_code=400, detail="Could not detect pose in image")

        # Save image
        angle_filename = f"{session_id}_{angle_type}.jpg"
        angle_path = os.path.join(UPLOAD_DIR, angle_filename)
        preprocess.save_bytes_to_file(image_bytes, angle_path)

        # Store landmarks in session
        SESSIONS[session_id]["angles"][angle_type] = {
            "landmarks": landmarks["landmarks"],
            "image": angle_filename,
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }

        return JSONResponse({
            "status": "ok",
            "angle_type": angle_type,
            "landmarks_count": len(landmarks["landmarks"]),
            "image_saved": angle_filename,
            "avg_visibility": sum(l.get("visibility", 0) for l in landmarks["landmarks"]) / len(landmarks["landmarks"]),
        })

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/measure/extract")
async def measure_extract(session_id: str):
    """Extract all measurements from captured angles.

    Args:
        session_id: Session with calibration and captured angles

    Returns:
        All 20+ measurements in centimeters
    """
    if not session_id or session_id not in SESSIONS:
        raise HTTPException(status_code=400, detail="Invalid session_id")

    session = SESSIONS[session_id]
    calibration = session.get("calibration")
    angles = session.get("angles", {})

    if not calibration:
        raise HTTPException(status_code=400, detail="No calibration data. Run calibration first.")

    if not angles.get("front"):
        raise HTTPException(status_code=400, detail="Front view is required. Capture front view first.")

    try:
        # Extract measurements using calibration
        extractor = TailorMeasurementExtractor(calibration_data=calibration)

        landmarks_front = angles.get("front", {}).get("landmarks", [])
        landmarks_side = angles.get("side", {}).get("landmarks")
        landmarks_back = angles.get("back", {}).get("landmarks")

        measurements = extractor.extract_all_measurements(
            landmarks_front=landmarks_front,
            landmarks_side=landmarks_side,
            landmarks_back=landmarks_back,
        )

        # Store measurements in session
        session["measurements"] = measurements

        return JSONResponse({
            "status": "ok",
            "measurements": measurements,
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/customer/save")
async def customer_save(request: Request):
    """Save complete customer profile with measurements.

    Args:
        request: JSON body with customer_info, session_id, measurements

    Returns:
        Customer ID and confirmation
    """
    try:
        payload = await request.json()
        session_id = payload.get("session_id")
        customer_info = payload.get("customer_info", {})

        if not session_id or session_id not in SESSIONS:
            raise HTTPException(status_code=400, detail="Invalid session_id")

        session = SESSIONS[session_id]
        measurements = session.get("measurements")
        calibration = session.get("calibration")
        angles = session.get("angles")

        if not measurements:
            raise HTTPException(status_code=400, detail="No measurements found. Run extraction first.")

        # Create customer profile
        customer_id = str(uuid.uuid4())
        customer_profile = {
            "customer_id": customer_id,
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "personal_info": {
                "name": customer_info.get("name", ""),
                "phone": customer_info.get("phone", ""),
                "email": customer_info.get("email", ""),
            },
            "calibration": calibration,
            "measurements": measurements,
            "images": {
                angle: angles.get(angle, {}).get("image", "")
                for angle in ["front", "side", "back"]
            },
            "landmarks": {
                angle: angles.get(angle, {}).get("landmarks", [])
                for angle in ["front", "side", "back"]
            },
        }

        # Save to customer-specific file
        customer_file = os.path.join(CUSTOMERS_DIR, f"{customer_id}_measurements.json")
        with open(customer_file, "w", encoding="utf-8") as f:
            json.dump(customer_profile, f, indent=2)

        # Clean up session
        del SESSIONS[session_id]

        return JSONResponse({
            "status": "ok",
            "customer_id": customer_id,
            "file_saved": os.path.basename(customer_file),
            "measurements_count": len(measurements.get("upper_body", {}))
            + len(measurements.get("torso", {}))
            + len(measurements.get("lower_body", {})),
        })

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/customer/{customer_id}")
def customer_get(customer_id: str):
    """Retrieve customer profile and measurements.

    Args:
        customer_id: Customer UUID

    Returns:
        Complete customer profile with all measurements
    """
    try:
        customer_file = os.path.join(CUSTOMERS_DIR, f"{customer_id}_measurements.json")

        if not os.path.exists(customer_file):
            raise HTTPException(status_code=404, detail="Customer not found")

        with open(customer_file, "r", encoding="utf-8") as f:
            customer_data = json.load(f)

        return JSONResponse({
            "status": "ok",
            "customer": customer_data,
        })

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/customer/{customer_id}/history")
def customer_history(customer_id: str):
    """Get measurement history for a customer.

    Args:
        customer_id: Customer UUID

    Returns:
        List of all measurements over time
    """
    try:
        # For now, return single latest measurement
        # In production with database, would query all historical records
        customer_file = os.path.join(CUSTOMERS_DIR, f"{customer_id}_measurements.json")

        if not os.path.exists(customer_file):
            raise HTTPException(status_code=404, detail="Customer not found")

        with open(customer_file, "r", encoding="utf-8") as f:
            customer_data = json.load(f)

        return JSONResponse({
            "status": "ok",
            "history": [customer_data],  # Currently just the latest
            "total_records": 1,
        })

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/favicon.ico")
def favicon():
    """Serve favicon."""
    path = os.path.join(STATIC_DIR, "favicon.ico")
    if not os.path.exists(path):
        raise HTTPException(status_code=404)
    return FileResponse(path)
