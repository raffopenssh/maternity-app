#!/usr/bin/env python3
"""
Calculate OSRM travel times to top 10 nearest wards per municipality.
Stores ALL ward times, not just the minimum, for closure simulations.
"""

import json
import math
import time
import requests
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'
PROGRESS_FILE = DATA_DIR / 'osrm_all_wards_progress.json'
OUTPUT_FILE = DATA_DIR / 'municipalities_all_wards.json'

BATCH_SIZE = 50
TOP_N_WARDS = 10

def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    return R * c

def get_osrm_table(sources, destinations, retries=3):
    """Get travel times using OSRM table API."""
    all_coords = sources + destinations
    coords_str = ';'.join(f"{lon},{lat}" for lat, lon in all_coords)
    sources_str = ';'.join(str(i) for i in range(len(sources)))
    dests_str = ';'.join(str(i) for i in range(len(sources), len(all_coords)))
    
    url = f"http://router.project-osrm.org/table/v1/driving/{coords_str}?sources={sources_str}&destinations={dests_str}"
    
    for attempt in range(retries):
        try:
            resp = requests.get(url, timeout=30)
            if resp.status_code == 200:
                data = resp.json()
                if data.get('code') == 'Ok':
                    durations = data.get('durations', [])
                    return [[d/60 if d is not None else None for d in row] for row in durations]
            elif resp.status_code == 429:
                print(" [rate limited]", end='', flush=True)
                time.sleep(10)
            else:
                print(f" [HTTP {resp.status_code}]", end='', flush=True)
                time.sleep(2)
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
        wards = [w for w in json.load(f) if 'lat' in w and 'lon' in w]
    
    ward_lookup = {w['id']: w for w in wards}
    
    progress = load_progress()
    completed = set(progress['completed_gkz'])
    results = progress['results']
    
    print(f"Loaded {len(municipalities)} municipalities, {len(wards)} wards")
    print(f"Already completed: {len(completed)} municipalities")
    
    remaining = [m for m in municipalities if m['gkz'] not in completed]
    print(f"Remaining: {len(remaining)} municipalities")
    
    if not remaining:
        print("All done!")
        generate_output(municipalities, results, ward_lookup)
        return
    
    for i in range(0, len(remaining), BATCH_SIZE):
        batch = remaining[i:i+BATCH_SIZE]
        progress_pct = (len(completed) / len(municipalities)) * 100
        print(f"\nBatch {i//BATCH_SIZE + 1}: {len(batch)} municipalities ({progress_pct:.1f}% done)")
        
        # For each municipality, find top N wards by distance
        muni_top_wards = {}
        all_ward_ids = set()
        
        for m in batch:
            dists = [(w['id'], haversine(m['lat'], m['lon'], w['lat'], w['lon'])) for w in wards]
            dists.sort(key=lambda x: x[1])
            top = dists[:TOP_N_WARDS]
            muni_top_wards[m['gkz']] = top  # [(ward_id, dist), ...]
            all_ward_ids.update(wid for wid, d in top)
        
        # Build ward list for query
        ward_list = [ward_lookup[wid] for wid in all_ward_ids]
        ward_id_list = [w['id'] for w in ward_list]
        
        # Query OSRM
        sources = [(m['lat'], m['lon']) for m in batch]
        destinations = [(w['lat'], w['lon']) for w in ward_list]
        
        print(f"  Querying {len(sources)} sources x {len(destinations)} destinations...", end='', flush=True)
        times_matrix = get_osrm_table(sources, destinations)
        
        if times_matrix is None:
            print(" FAILED - skipping batch")
            time.sleep(5)
            continue
        
        print(" OK")
        
        # Store ALL ward times for each municipality
        for j, m in enumerate(batch):
            gkz = m['gkz']
            row = times_matrix[j]
            
            ward_times = {}
            for wid, dist in muni_top_wards[gkz]:
                if wid in ward_id_list:
                    idx = ward_id_list.index(wid)
                    t = row[idx]
                    if t is not None:
                        ward_times[wid] = round(t, 1)
            
            # Find best ward
            if ward_times:
                best_ward = min(ward_times, key=ward_times.get)
                best_time = ward_times[best_ward]
            else:
                best_ward = muni_top_wards[gkz][0][0] if muni_top_wards[gkz] else None
                best_time = None
            
            results[gkz] = {
                'ward_times': ward_times,  # ALL times to top 10 wards
                'nearest_ward': best_ward,
                'time_min': best_time
            }
            completed.add(gkz)
            
            print(f"    {m['name'][:25]:25} -> {best_ward}: {best_time} min ({len(ward_times)} wards stored)")
        
        # Save progress
        progress['completed_gkz'] = list(completed)
        progress['results'] = results
        save_progress(progress)
        time.sleep(1)
    
    generate_output(municipalities, results, ward_lookup)

def generate_output(municipalities, results, ward_lookup):
    print("\nGenerating output...")
    
    # Load existing base data
    with open(DATA_DIR / 'municipalities_with_times.json', 'r', encoding='utf-8') as f:
        existing = {m['gkz']: m for m in json.load(f)}
    
    output = []
    for m in municipalities:
        gkz = m['gkz']
        base = existing.get(gkz, m)
        
        if gkz in results:
            r = results[gkz]
            output.append({
                **base,
                'nearest_ward': r['nearest_ward'],
                'time_min': r['time_min'] if r['time_min'] else base.get('time_min', 30),
                'ward_times': r['ward_times']  # Store all ward times!
            })
        else:
            output.append(base)
    
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False)
    
    print(f"Output saved to {OUTPUT_FILE}")
    
    # Stats
    with_times = [m for m in output if 'ward_times' in m]
    print(f"\nMunicipalities with ward_times: {len(with_times)}")
    if with_times:
        avg_wards = sum(len(m['ward_times']) for m in with_times) / len(with_times)
        print(f"Average wards per municipality: {avg_wards:.1f}")

if __name__ == '__main__':
    main()
