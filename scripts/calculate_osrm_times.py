#!/usr/bin/env python3
"""
Standalone OSRM travel time calculator.
Run this separately from the web server - it saves progress to disk.

Usage: python3 scripts/calculate_osrm_times.py
"""

import json
import math
import time
import requests
import os
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'
PROGRESS_FILE = DATA_DIR / 'osrm_progress.json'
OUTPUT_FILE = DATA_DIR / 'municipalities_osrm.json'

# Rate limiting
DELAY_BETWEEN_REQUESTS = 0.05  # 50ms between OSRM calls

def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    return R * c

def get_osrm_travel_time(lat1, lon1, lat2, lon2):
    """Get actual travel time from OSRM"""
    try:
        url = f"http://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=false"
        resp = requests.get(url, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if data.get('code') == 'Ok' and data.get('routes'):
                duration_sec = data['routes'][0]['duration']
                return round(duration_sec / 60, 1)
    except Exception as e:
        print(f"  OSRM error: {e}")
    return None

def load_progress():
    """Load progress from disk"""
    if PROGRESS_FILE.exists():
        with open(PROGRESS_FILE, 'r') as f:
            return json.load(f)
    return {'completed_gkz': [], 'results': {}}

def save_progress(progress):
    """Save progress to disk"""
    with open(PROGRESS_FILE, 'w') as f:
        json.dump(progress, f)

def main():
    # Load data
    print("Loading data...")
    with open(DATA_DIR / 'municipalities.json', 'r', encoding='utf-8') as f:
        municipalities = json.load(f)
    
    with open(DATA_DIR / 'maternity_wards.json', 'r', encoding='utf-8') as f:
        wards = json.load(f)
    
    # Load progress
    progress = load_progress()
    completed = set(progress['completed_gkz'])
    results = progress['results']
    
    print(f"Loaded {len(municipalities)} municipalities, {len(wards)} wards")
    print(f"Already completed: {len(completed)} municipalities")
    
    # Filter to municipalities that need processing
    remaining = [m for m in municipalities if m['gkz'] not in completed]
    print(f"Remaining: {len(remaining)} municipalities")
    
    if not remaining:
        print("All done!")
        return
    
    # Process each municipality
    for i, muni in enumerate(remaining):
        gkz = muni['gkz']
        print(f"[{len(completed)+1}/{len(municipalities)}] {muni['name']} ({gkz})...", end=' ', flush=True)
        
        # Pre-filter: only check nearest 5 wards by straight-line distance
        wards_with_dist = []
        for ward in wards:
            if 'lat' not in ward or 'lon' not in ward:
                continue
            dist = haversine(muni['lat'], muni['lon'], ward['lat'], ward['lon'])
            wards_with_dist.append((ward, dist))
        
        wards_with_dist.sort(key=lambda x: x[1])
        nearest_wards = wards_with_dist[:5]
        
        # Find nearest by OSRM time
        min_time = float('inf')
        nearest_id = None
        
        for ward, straight_dist in nearest_wards:
            osrm_time = get_osrm_travel_time(
                muni['lat'], muni['lon'],
                ward['lat'], ward['lon']
            )
            
            if osrm_time and osrm_time < min_time:
                min_time = osrm_time
                nearest_id = ward['id']
            
            time.sleep(DELAY_BETWEEN_REQUESTS)
        
        # Store result
        if nearest_id and min_time < float('inf'):
            results[gkz] = {
                'osrm_time_min': min_time,
                'osrm_nearest_ward': nearest_id
            }
            print(f"{min_time} min to {nearest_id}")
        else:
            print("failed")
        
        completed.add(gkz)
        
        # Save progress every 10 municipalities
        if (len(completed)) % 10 == 0:
            progress['completed_gkz'] = list(completed)
            progress['results'] = results
            save_progress(progress)
            print(f"  [Progress saved: {len(completed)}/{len(municipalities)}]")
    
    # Final save
    progress['completed_gkz'] = list(completed)
    progress['results'] = results
    save_progress(progress)
    
    # Merge results into municipalities file
    print("\nMerging results...")
    with open(DATA_DIR / 'municipalities_with_times.json', 'r', encoding='utf-8') as f:
        munis_with_times = json.load(f)
    
    for m in munis_with_times:
        gkz = m['gkz']
        if gkz in results:
            m['osrm_time_min'] = results[gkz]['osrm_time_min']
            m['osrm_nearest_ward'] = results[gkz]['osrm_nearest_ward']
    
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(munis_with_times, f, ensure_ascii=False, indent=2)
    
    print(f"Done! Results saved to {OUTPUT_FILE}")

if __name__ == '__main__':
    main()
