#!/usr/bin/env python3
"""
Fast OSRM travel time calculator using table API.
Processes multiple municipalities per request.
"""

import json
import math
import time
import requests
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'
PROGRESS_FILE = DATA_DIR / 'osrm_progress_fast.json'
OUTPUT_FILE = DATA_DIR / 'municipalities_osrm_v2.json'

# OSRM table API can handle many sources to many destinations
BATCH_SIZE = 50  # municipalities per batch
TOP_N_WARDS = 10  # Check top N wards by distance

def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    return R * c

def get_osrm_table(sources, destinations, retries=3):
    """
    Get travel times from multiple sources to multiple destinations using OSRM table API.
    sources: list of (lat, lon)
    destinations: list of (lat, lon)
    Returns: 2D array of times in minutes, or None on failure
    """
    # Build coordinates string
    all_coords = sources + destinations
    coords_str = ';'.join(f"{lon},{lat}" for lat, lon in all_coords)
    
    # Source indices are 0 to len(sources)-1
    # Destination indices are len(sources) to end
    sources_str = ';'.join(str(i) for i in range(len(sources)))
    dests_str = ';'.join(str(i) for i in range(len(sources), len(all_coords)))
    
    url = f"http://router.project-osrm.org/table/v1/driving/{coords_str}?sources={sources_str}&destinations={dests_str}"
    
    for attempt in range(retries):
        try:
            resp = requests.get(url, timeout=30)
            if resp.status_code == 200:
                data = resp.json()
                if data.get('code') == 'Ok':
                    # durations is a 2D array: [sources][destinations] in seconds
                    durations = data.get('durations', [])
                    # Convert to minutes
                    return [[d/60 if d is not None else None for d in row] for row in durations]
            elif resp.status_code == 429:
                print(f" [rate limited]", end='', flush=True)
                time.sleep(10)
            else:
                print(f" [HTTP {resp.status_code}]", end='', flush=True)
                time.sleep(2)
        except requests.exceptions.Timeout:
            print(f" [timeout]", end='', flush=True)
            time.sleep(5)
        except Exception as e:
            print(f" [error: {e}]", end='', flush=True)
            time.sleep(2)
    return None

def load_progress():
    if PROGRESS_FILE.exists():
        with open(PROGRESS_FILE, 'r') as f:
            return json.load(f)
    return {'completed_gkz': [], 'results': {}}

def save_progress(progress):
    with open(PROGRESS_FILE, 'w') as f:
        json.dump(progress, f)

def main():
    print("Loading data...")
    with open(DATA_DIR / 'municipalities.json', 'r', encoding='utf-8') as f:
        municipalities = json.load(f)
    
    with open(DATA_DIR / 'maternity_wards.json', 'r', encoding='utf-8') as f:
        wards = json.load(f)
    
    # Filter wards with coordinates
    wards = [w for w in wards if 'lat' in w and 'lon' in w]
    
    progress = load_progress()
    completed = set(progress['completed_gkz'])
    results = progress['results']
    
    print(f"Loaded {len(municipalities)} municipalities, {len(wards)} wards")
    print(f"Already completed: {len(completed)} municipalities")
    
    remaining = [m for m in municipalities if m['gkz'] not in completed]
    print(f"Remaining: {len(remaining)} municipalities")
    
    if not remaining:
        print("All done!")
        generate_output(municipalities, results)
        return
    
    # Process in batches - each municipality checks its top 10 nearest wards
    # We'll group municipalities that share similar nearest wards
    
    start_time = time.time()
    batch_num = 0
    
    for i in range(0, len(remaining), BATCH_SIZE):
        batch = remaining[i:i+BATCH_SIZE]
        batch_num += 1
        
        elapsed = time.time() - start_time
        progress_pct = (len(completed) / len(municipalities)) * 100
        
        print(f"\nBatch {batch_num}: {len(batch)} municipalities ({progress_pct:.1f}% done)")
        
        # For this batch, find all wards we need to check
        # Each municipality checks its top N nearest by distance
        muni_wards = {}  # gkz -> list of ward ids to check
        all_ward_ids = set()
        
        for m in batch:
            dists = [(w['id'], haversine(m['lat'], m['lon'], w['lat'], w['lon'])) for w in wards]
            dists.sort(key=lambda x: x[1])
            top_wards = [d[0] for d in dists[:TOP_N_WARDS]]
            muni_wards[m['gkz']] = top_wards
            all_ward_ids.update(top_wards)
        
        # Get ward coordinates
        ward_lookup = {w['id']: w for w in wards}
        ward_list = [ward_lookup[wid] for wid in all_ward_ids if wid in ward_lookup]
        
        # Build source (municipalities) and destination (wards) lists
        sources = [(m['lat'], m['lon']) for m in batch]
        destinations = [(w['lat'], w['lon']) for w in ward_list]
        ward_id_list = [w['id'] for w in ward_list]
        
        print(f"  Querying {len(sources)} sources x {len(destinations)} destinations...", end='', flush=True)
        
        # Query OSRM
        times_matrix = get_osrm_table(sources, destinations)
        
        if times_matrix is None:
            print(" FAILED - will retry individually")
            # Fall back to individual queries
            for m in batch:
                gkz = m['gkz']
                min_time = float('inf')
                nearest_id = None
                
                for wid in muni_wards[gkz]:
                    w = ward_lookup.get(wid)
                    if not w:
                        continue
                    # Individual query
                    url = f"http://router.project-osrm.org/route/v1/driving/{m['lon']},{m['lat']};{w['lon']},{w['lat']}?overview=false"
                    try:
                        resp = requests.get(url, timeout=10)
                        if resp.status_code == 200:
                            data = resp.json()
                            if data.get('code') == 'Ok' and data.get('routes'):
                                t = data['routes'][0]['duration'] / 60
                                if t < min_time:
                                    min_time = t
                                    nearest_id = wid
                    except:
                        pass
                    time.sleep(0.1)
                
                if nearest_id:
                    results[gkz] = {
                        'osrm_time_min': round(min_time, 1),
                        'osrm_nearest_ward': nearest_id
                    }
                completed.add(gkz)
            continue
        
        print(" OK")
        
        # Process results
        for j, m in enumerate(batch):
            gkz = m['gkz']
            row = times_matrix[j]
            
            # Find minimum time among the wards we care about
            min_time = float('inf')
            nearest_id = None
            
            for wid in muni_wards[gkz]:
                if wid in ward_id_list:
                    idx = ward_id_list.index(wid)
                    t = row[idx]
                    if t is not None and t < min_time:
                        min_time = t
                        nearest_id = wid
            
            if nearest_id and min_time < float('inf'):
                results[gkz] = {
                    'osrm_time_min': round(min_time, 1),
                    'osrm_nearest_ward': nearest_id
                }
                print(f"    {m['name'][:25]:25} -> {min_time:5.1f} min to {nearest_id}")
            else:
                print(f"    {m['name'][:25]:25} -> FAILED")
            
            completed.add(gkz)
        
        # Save progress
        progress['completed_gkz'] = list(completed)
        progress['results'] = results
        save_progress(progress)
        
        # Rate limit between batches
        time.sleep(1)
    
    # Generate output
    generate_output(municipalities, results)

def generate_output(municipalities, results):
    print("\nGenerating output...")
    
    output = []
    for m in municipalities:
        gkz = m['gkz']
        if gkz in results:
            osrm = results[gkz]
            output.append({
                **m,
                'osrm_time_min': osrm['osrm_time_min'],
                'osrm_nearest_ward': osrm['osrm_nearest_ward'],
            })
        else:
            output.append(m)
    
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    
    print(f"Output saved to {OUTPUT_FILE}")
    
    osrm_times = [results[gkz]['osrm_time_min'] for gkz in results]
    if osrm_times:
        print(f"\nStats:")
        print(f"  Municipalities with OSRM: {len(osrm_times)}")
        print(f"  Avg: {sum(osrm_times)/len(osrm_times):.1f} min")
        print(f"  Max: {max(osrm_times):.1f} min")
        print(f"  >45 min: {sum(1 for t in osrm_times if t > 45)}")
        print(f"  >60 min: {sum(1 for t in osrm_times if t > 60)}")

if __name__ == '__main__':
    main()
