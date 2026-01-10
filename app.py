#!/usr/bin/env python3
"""
Austrian Maternity Ward Accessibility Map
German-language web app showing travel times to closest maternity ward
"""

import json
import math
import os
import tempfile
import subprocess
from flask import Flask, render_template, jsonify, request, send_file, Response
import sqlite3
import requests

app = Flask(__name__)
DATABASE = 'data/closures.db'

# Load data at startup
with open('data/municipalities_with_times.json', 'r', encoding='utf-8') as f:
    MUNICIPALITIES = json.load(f)

with open('data/maternity_wards.json', 'r', encoding='utf-8') as f:
    MATERNITY_WARDS = json.load(f)

with open('data/gemeinden_geo.json', 'r', encoding='utf-8') as f:
    GEOJSON = json.load(f)

def haversine(lat1, lon1, lat2, lon2):
    """Calculate distance between two points in km"""
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))
    return R * c

# Calibration from OSRM sampling of 100 Austrian municipalities
# Roads are ~1.56x longer than straight-line, average speed ~49 km/h
CALIBRATION = {
    'dist_ratio': 1.56,      # Driving distance / straight-line distance
    'avg_speed_kmh': 49,     # Average driving speed in Austria
    'min_per_km': 1.92       # Minutes per km of straight-line distance
}

def estimate_travel_time(straight_dist_km):
    """Estimate travel time in minutes from straight-line distance.
    
    Based on OSRM calibration:
    - Austrian roads are ~1.56x longer than straight-line (mountains, valleys)
    - Average driving speed is ~49 km/h (not 60+ as often assumed)
    - This gives ~1.92 minutes per km of straight-line distance
    """
    # Apply calibrated conversion factor
    return straight_dist_km * CALIBRATION['min_per_km']

def query_osrm_table(sources, destinations):
    """Query OSRM table API for travel times from sources to destinations.
    sources: list of (lat, lon)
    destinations: list of (lat, lon)
    Returns: 2D array of times in minutes [sources][destinations], or None on failure
    """
    if not sources or not destinations:
        return None
    
    all_coords = sources + destinations
    coords_str = ';'.join(f"{lon},{lat}" for lat, lon in all_coords)
    sources_str = ';'.join(str(i) for i in range(len(sources)))
    dests_str = ';'.join(str(i) for i in range(len(sources), len(all_coords)))
    
    url = f"http://router.project-osrm.org/table/v1/driving/{coords_str}?sources={sources_str}&destinations={dests_str}"
    
    try:
        resp = requests.get(url, timeout=30)
        if resp.status_code == 200:
            data = resp.json()
            if data.get('code') == 'Ok':
                durations = data.get('durations', [])
                return [[d/60 if d is not None else None for d in row] for row in durations]
    except:
        pass
    return None

def init_db():
    """Initialize the database for tracking closure attempts"""
    conn = sqlite3.connect(DATABASE)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS closure_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ward_id TEXT NOT NULL,
            ward_name TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            ip_address TEXT
        )
    ''')
    conn.commit()
    conn.close()

def log_closure_attempt(ward_id, ward_name, ip_address):
    """Log a closure attempt"""
    conn = sqlite3.connect(DATABASE)
    c = conn.cursor()
    c.execute(
        'INSERT INTO closure_attempts (ward_id, ward_name, ip_address) VALUES (?, ?, ?)',
        (ward_id, ward_name, ip_address)
    )
    conn.commit()
    conn.close()

def get_closure_stats():
    """Get statistics on closure attempts"""
    conn = sqlite3.connect(DATABASE)
    c = conn.cursor()
    c.execute('''
        SELECT ward_id, ward_name, COUNT(*) as attempts
        FROM closure_attempts
        GROUP BY ward_id
        ORDER BY attempts DESC
    ''')
    results = c.fetchall()
    conn.close()
    return [{'ward_id': r[0], 'ward_name': r[1], 'attempts': r[2]} for r in results]

# OSRM calculation is now done via standalone script:
# python3 scripts/calculate_osrm_times.py
# Progress is saved to data/osrm_progress.json

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/quellen')
def sources():
    return render_template('sources.html')

@app.route('/sitemap.xml')
def sitemap():
    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://maternity-ward-closure.exe.xyz:8000/</loc>
    <changefreq>weekly</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>https://maternity-ward-closure.exe.xyz:8000/quellen</loc>
    <changefreq>monthly</changefreq>
    <priority>0.5</priority>
  </url>
</urlset>'''
    return xml, 200, {'Content-Type': 'application/xml'}

@app.route('/api/wards')
def get_wards():
    """Return all maternity wards"""
    return jsonify(MATERNITY_WARDS)

@app.route('/api/municipalities')
def get_municipalities():
    """Return all municipalities with population data"""
    return jsonify(MUNICIPALITIES)

@app.route('/api/geojson')
def get_geojson():
    """Return GeoJSON for municipality boundaries"""
    return jsonify(GEOJSON)

@app.route('/api/calculate', methods=['POST'])
def calculate_times():
    """Calculate travel times with specified wards closed"""
    data = request.json
    closed_wards = set(data.get('closed_wards', []))
    
    # Log closure attempts
    ip_address = request.remote_addr
    for ward_id in closed_wards:
        ward = next((w for w in MATERNITY_WARDS if w['id'] == ward_id), None)
        if ward:
            log_closure_attempt(ward_id, ward['name'], ip_address)
    
    # Filter active wards
    active_wards = [w for w in MATERNITY_WARDS if w['id'] not in closed_wards]
    active_ward_lookup = {w['id']: w for w in active_wards if 'lat' in w and 'lon' in w}
    
    # Separate municipalities into affected (need recalc) and unaffected
    affected = []
    results = []
    
    for m in MUNICIPALITIES:
        # If no closures and we have pre-calculated OSRM time, use it
        if not closed_wards and 'time_min' in m:
            results.append({
                'gkz': m['gkz'],
                'name': m['name'],
                'population': m['population'],
                'women_15_44': m.get('women_15_44', 0),
                'expected_births': m.get('expected_births', 0),
                'lat': m['lat'],
                'lon': m['lon'],
                'nearest_ward': m.get('nearest_ward'),
                'distance_km': m.get('nearest_dist_km', 0),
                'time_min': m['time_min']
            })
            continue
        
        # Check if municipality's current nearest ward is still active
        current_nearest = m.get('nearest_ward')
        if current_nearest and current_nearest in active_ward_lookup:
            # Current nearest ward is still open - use existing OSRM time
            results.append({
                'gkz': m['gkz'],
                'name': m['name'],
                'population': m['population'],
                'women_15_44': m.get('women_15_44', 0),
                'expected_births': m.get('expected_births', 0),
                'lat': m['lat'],
                'lon': m['lon'],
                'nearest_ward': current_nearest,
                'distance_km': m.get('nearest_dist_km', 0),
                'time_min': m.get('time_min', 30)
            })
        else:
            # Nearest ward is closed - need to recalculate
            affected.append(m)
    
    # Batch OSRM query for affected municipalities
    if affected:
        # For each affected municipality, find top 3 nearest active wards by distance
        muni_top_wards = {}  # gkz -> [(ward, dist), ...]
        all_candidate_wards = set()
        
        for m in affected:
            ward_dists = []
            for w in active_wards:
                if 'lat' in w and 'lon' in w:
                    dist = haversine(m['lat'], m['lon'], w['lat'], w['lon'])
                    ward_dists.append((w, dist))
            ward_dists.sort(key=lambda x: x[1])
            top3 = ward_dists[:3]
            muni_top_wards[m['gkz']] = top3
            for w, d in top3:
                all_candidate_wards.add(w['id'])
        
        # Build ward list for OSRM query
        ward_list = [w for w in active_wards if w['id'] in all_candidate_wards]
        ward_id_to_idx = {w['id']: i for i, w in enumerate(ward_list)}
        
        # Query OSRM table API - sources = affected munis, destinations = candidate wards
        sources = [(m['lat'], m['lon']) for m in affected]
        destinations = [(w['lat'], w['lon']) for w in ward_list]
        
        times_matrix = query_osrm_table(sources, destinations)
        
        # Process results
        for i, m in enumerate(affected):
            gkz = m['gkz']
            best_ward = None
            best_time = float('inf')
            best_dist = 0
            
            for w, dist in muni_top_wards[gkz]:
                wid = w['id']
                if times_matrix and wid in ward_id_to_idx:
                    idx = ward_id_to_idx[wid]
                    t = times_matrix[i][idx]
                    if t is not None and t < best_time:
                        best_time = t
                        best_ward = wid
                        best_dist = dist
                else:
                    # Fallback to estimate if OSRM failed
                    t = estimate_travel_time(dist)
                    if t < best_time:
                        best_time = t
                        best_ward = wid
                        best_dist = dist
            
            results.append({
                'gkz': gkz,
                'name': m['name'],
                'population': m['population'],
                'women_15_44': m.get('women_15_44', 0),
                'expected_births': m.get('expected_births', 0),
                'lat': m['lat'],
                'lon': m['lon'],
                'nearest_ward': best_ward,
                'distance_km': round(best_dist, 1),
                'time_min': round(best_time, 1)
            })
    
    # Calculate summary statistics
    times = [r['time_min'] for r in results]
    populations = [r['population'] for r in results]
    pop_weighted_time = sum(t * p for t, p in zip(times, populations)) / sum(populations)
    
    above_30 = sum(1 for t in times if t > 30)
    above_45 = sum(1 for t in times if t > 45)
    above_60 = sum(1 for t in times if t > 60)
    
    pop_above_30 = sum(p for t, p in zip(times, populations) if t > 30)
    pop_above_45 = sum(p for t, p in zip(times, populations) if t > 45)
    pop_above_60 = sum(p for t, p in zip(times, populations) if t > 60)
    
    # Women 15-44 above thresholds
    women_list = [r.get('women_15_44', 0) for r in results]
    women_above_45 = sum(w for t, w in zip(times, women_list) if t > 45)
    
    # Get list of municipalities with longest travel times (for display)
    sorted_results = sorted(results, key=lambda x: -x['time_min'])
    worst_municipalities = [
        {'name': r['name'], 'time_min': r['time_min'], 'population': r['population'], 
         'women_15_44': r.get('women_15_44', 0), 'lat': r['lat'], 'lon': r['lon'], 'gkz': r['gkz']}
        for r in sorted_results[:10]
    ]
    
    # Municipalities above 45 min threshold
    above_45_list = [
        {'name': r['name'], 'time_min': r['time_min'], 'population': r['population'],
         'women_15_44': r.get('women_15_44', 0), 'lat': r['lat'], 'lon': r['lon'], 'gkz': r['gkz']}
        for r in sorted_results if r['time_min'] > 45
    ][:15]  # Limit to 15 for display
    
    return jsonify({
        'municipalities': results,
        'stats': {
            'max_time': max(times),
            'avg_time': round(sum(times) / len(times), 1),
            'pop_weighted_avg': round(pop_weighted_time, 1),
            'above_30_min': above_30,
            'above_45_min': above_45,
            'above_60_min': above_60,
            'pop_above_30_min': pop_above_30,
            'pop_above_45_min': pop_above_45,
            'women_above_45_min': women_above_45,
            'pop_above_60_min': pop_above_60,
            'active_wards': len(active_wards),
            'total_wards': len(MATERNITY_WARDS),
            'worst_municipalities': worst_municipalities,
            'above_45_list': above_45_list
        }
    })

@app.route('/api/closure_stats')
def closure_stats():
    """Return statistics on closure attempts"""
    return jsonify(get_closure_stats())

# Gravity model parameters
GRAVITY_BETA = 1.5  # Distance decay exponent

def get_max_births_per_bed(beds):
    """Get capacity limit based on hospital size.
    
    Larger hospitals (especially university/tertiary centers) have lower
    throughput per bed due to handling complex cases.
    """
    if beds >= 100:  # Very large (tertiary centers like AKH)
        return 26
    elif beds >= 80:  # Large university hospitals
        return 38
    elif beds >= 50:  # Medium hospitals  
        return 38
    else:  # Smaller regional hospitals
        return 45

def calculate_gravity_shares(muni, active_wards):
    """Calculate probability share for each ward using gravity model.
    
    Gravity model: attraction = beds / distance^beta
    This reflects that larger hospitals draw patients from further away.
    """
    attractions = {}
    
    for w in active_wards:
        if 'lat' not in w or 'lon' not in w:
            continue
        
        dist = haversine(muni['lat'], muni['lon'], w['lat'], w['lon'])
        dist = max(dist, 1.0)  # Minimum 1km to avoid division issues
        
        # Gravity: beds / distance^beta
        attraction = w['beds'] / (dist ** GRAVITY_BETA)
        attractions[w['id']] = attraction
    
    # Normalize to probabilities
    total = sum(attractions.values())
    if total > 0:
        return {wid: att/total for wid, att in attractions.items()}
    return {}

def calculate_capacity_constrained_births(active_wards, municipalities_data):
    """Calculate births with capacity constraints.
    
    Uses gravity model for initial allocation, then caps hospitals
    at realistic capacity and redistributes overflow.
    """
    ward_births = {w['id']: 0 for w in active_wards}
    ward_women = {w['id']: 0 for w in active_wards}
    
    # Step 1: Initial gravity allocation
    for m in municipalities_data:
        births = m.get('expected_births', 0)
        women = m.get('women_15_44', 0)
        shares = calculate_gravity_shares(m, active_wards)
        
        for wid, share in shares.items():
            ward_births[wid] += births * share
            ward_women[wid] += women * share
    
    # Step 2: Apply capacity constraints iteratively
    ward_capacity = {w['id']: w['beds'] * get_max_births_per_bed(w['beds']) for w in active_wards}
    
    for iteration in range(20):
        overflow_total = 0
        capped_wards = set()
        
        for wid, births in ward_births.items():
            if births > ward_capacity[wid]:
                overflow_total += births - ward_capacity[wid]
                capped_wards.add(wid)
        
        if overflow_total < 10:  # Converged
            break
        
        uncapped_wards = [w for w in active_wards if w['id'] not in capped_wards 
                         and ward_births[w['id']] < ward_capacity[w['id']]]
        
        if not uncapped_wards:
            break
            
        total_available = sum(ward_capacity[w['id']] - ward_births[w['id']] for w in uncapped_wards)
        
        for wid in list(capped_wards):
            excess = ward_births[wid] - ward_capacity[wid]
            excess_ratio = excess / ward_births[wid] if ward_births[wid] > 0 else 0
            
            ward_births[wid] = ward_capacity[wid]
            ward_women[wid] *= (1 - excess_ratio)  # Proportionally reduce women too
            
            for w in uncapped_wards:
                available = ward_capacity[w['id']] - ward_births[w['id']]
                share = available / total_available if total_available > 0 else 0
                ward_births[w['id']] += excess * share
                ward_women[w['id']] += (excess * share / 0.0437) if excess > 0 else 0  # Approx women
    
    return ward_births, ward_women

@app.route('/api/ward_stats', methods=['POST'])
def ward_stats():
    """Calculate statistics for each ward using capacity-constrained gravity model.
    
    Uses a gravity model where attraction = beds / distance^beta,
    with capacity constraints to ensure realistic births per bed.
    """
    data = request.json
    closed_wards = set(data.get('closed_wards', []))
    
    # Filter active wards
    active_wards = [w for w in MATERNITY_WARDS if w['id'] not in closed_wards]
    
    # Calculate capacity-constrained births
    ward_births, ward_women = calculate_capacity_constrained_births(active_wards, MUNICIPALITIES)
    
    # Calculate constituency (primary ward) for each municipality
    ward_municipalities = {w['id']: [] for w in active_wards}
    ward_max_time = {w['id']: 0 for w in active_wards}
    
    for m in MUNICIPALITIES:
        shares = calculate_gravity_shares(m, active_wards)
        if shares:
            primary_ward = max(shares.keys(), key=lambda k: shares[k])
            ward_municipalities[primary_ward].append(m['gkz'])
            
            # Calculate travel time
            ward = next((w for w in active_wards if w['id'] == primary_ward), None)
            if ward and 'lat' in ward:
                dist = haversine(m['lat'], m['lon'], ward['lat'], ward['lon'])
                time_min = round(estimate_travel_time(dist), 0)
                ward_max_time[primary_ward] = max(ward_max_time[primary_ward], time_min)
    
    # Build response
    result = {}
    for ward in active_wards:
        wid = ward['id']
        
        result[wid] = {
            'ward_name': ward['name'],
            'beds': ward['beds'],
            'municipality_count': len(ward_municipalities[wid]),
            'municipalities': ward_municipalities[wid],
            'total_women_15_44': round(ward_women[wid]),
            'expected_births_year': round(ward_births[wid]),
            'max_travel_time': ward_max_time[wid],
            'births_per_bed': round(ward_births[wid] / ward['beds'], 1) if ward['beds'] > 0 else 0
        }
    
    return jsonify(result)

@app.route('/api/osrm/status')
def osrm_status():
    """Get OSRM calculation status from progress file"""
    progress_file = 'data/osrm_progress.json'
    try:
        if os.path.exists(progress_file):
            with open(progress_file, 'r') as f:
                progress = json.load(f)
            return jsonify({
                'completed': len(progress.get('completed_gkz', [])),
                'total': len(MUNICIPALITIES),
                'percent': round(100 * len(progress.get('completed_gkz', [])) / len(MUNICIPALITIES), 1)
            })
    except:
        pass
    return jsonify({'completed': 0, 'total': len(MUNICIPALITIES), 'percent': 0})

@app.route('/api/download/geopackage')
def download_geopackage():
    """Download current data as GeoPackage with municipalities and wards"""
    closed_param = request.args.get('closed', '')
    closed_wards = set(closed_param.split(',')) if closed_param else set()
    
    # Get active wards
    active_wards = [w for w in MATERNITY_WARDS if w['id'] not in closed_wards]
    
    # Calculate current state for all municipalities
    muni_data = []
    for m in MUNICIPALITIES:
        min_dist = float('inf')
        nearest = None
        for w in active_wards:
            if 'lat' in w and 'lon' in w:
                dist = haversine(m['lat'], m['lon'], w['lat'], w['lon'])
                if dist < min_dist:
                    min_dist = dist
                    nearest = w['id']
        
        time_min = round(estimate_travel_time(min_dist), 1)
        muni_data.append({
            'gkz': m['gkz'],
            'name': m['name'],
            'population': m['population'],
            'women_15_44': m.get('women_15_44', 0),
            'lat': m['lat'],
            'lon': m['lon'],
            'nearest_ward': nearest,
            'distance_km': round(min_dist, 1),
            'time_min': time_min
        })
    
    # Create GeoJSON for municipalities
    muni_features = []
    muni_lookup = {m['gkz']: m for m in muni_data}
    
    for feature in GEOJSON['features']:
        gkz = feature['properties'].get('iso')
        muni = muni_lookup.get(gkz)
        if muni:
            new_feature = {
                'type': 'Feature',
                'geometry': feature['geometry'],
                'properties': {
                    'gkz': gkz,
                    'name': muni['name'],
                    'population': muni['population'],
                    'women_15_44': muni['women_15_44'],
                    'nearest_ward': muni['nearest_ward'],
                    'distance_km': muni['distance_km'],
                    'time_min': muni['time_min']
                }
            }
            muni_features.append(new_feature)
    
    muni_geojson = {
        'type': 'FeatureCollection',
        'features': muni_features
    }
    
    # Create GeoJSON for wards (point layer)
    ward_features = []
    for w in MATERNITY_WARDS:
        if not w.get('lat') or not w.get('lon'):
            continue
        is_active = w['id'] not in closed_wards
        ward_features.append({
            'type': 'Feature',
            'geometry': {
                'type': 'Point',
                'coordinates': [w['lon'], w['lat']]
            },
            'properties': {
                'id': w['id'],
                'name': w['name'],
                'beds': w['beds'],
                'street': w.get('street', ''),
                'plz': w.get('plz', ''),
                'city': w.get('city', ''),
                'active': 1 if is_active else 0,
                'status': 'aktiv' if is_active else 'geschlossen'
            }
        })
    
    wards_geojson = {
        'type': 'FeatureCollection',
        'features': ward_features
    }
    
    # Create temporary files for conversion
    with tempfile.TemporaryDirectory() as tmpdir:
        muni_geojson_path = os.path.join(tmpdir, 'municipalities.geojson')
        wards_geojson_path = os.path.join(tmpdir, 'wards.geojson')
        gpkg_path = os.path.join(tmpdir, 'maternity_accessibility.gpkg')
        
        # Write GeoJSON files
        with open(muni_geojson_path, 'w') as f:
            json.dump(muni_geojson, f)
        with open(wards_geojson_path, 'w') as f:
            json.dump(wards_geojson, f)
        
        # Convert to GeoPackage using ogr2ogr
        try:
            # Add municipalities layer
            result = subprocess.run(
                ['ogr2ogr', '-f', 'GPKG', gpkg_path, muni_geojson_path, '-nln', 'gemeinden'],
                capture_output=True,
                text=True,
                timeout=30
            )
            if result.returncode != 0:
                raise Exception(f"ogr2ogr failed: {result.stderr}")
            
            # Add wards layer to existing GeoPackage
            result = subprocess.run(
                ['ogr2ogr', '-f', 'GPKG', '-update', '-append', gpkg_path, wards_geojson_path, '-nln', 'entbindungsstationen'],
                capture_output=True,
                text=True,
                timeout=30
            )
            if result.returncode != 0:
                raise Exception(f"ogr2ogr failed adding wards: {result.stderr}")
            
            # Generate filename with simulation info
            if closed_wards:
                filename = f'geburtshilfe_simulation_{len(closed_wards)}_geschlossen.gpkg'
            else:
                filename = 'geburtshilfe_erreichbarkeit.gpkg'
            
            # Read and return the GeoPackage
            with open(gpkg_path, 'rb') as f:
                gpkg_data = f.read()
            
            return Response(
                gpkg_data,
                mimetype='application/geopackage+sqlite3',
                headers={'Content-Disposition': f'attachment; filename={filename}'}
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, Exception) as e:
            # Fall back to GeoJSON if ogr2ogr not available or fails
            # Combine both layers in a simple structure
            combined = {
                'municipalities': muni_geojson,
                'wards': wards_geojson,
                'metadata': {
                    'closed_wards': list(closed_wards),
                    'active_wards_count': len(active_wards),
                    'total_wards_count': len(MATERNITY_WARDS)
                }
            }
            filename = 'geburtshilfe_erreichbarkeit.json' if not closed_wards else f'geburtshilfe_simulation_{len(closed_wards)}_geschlossen.json'
            return Response(
                json.dumps(combined),
                mimetype='application/json',
                headers={'Content-Disposition': f'attachment; filename={filename}'}
            )

if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=8000, debug=True)
