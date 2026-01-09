#!/usr/bin/env python3
"""
Austrian Maternity Ward Accessibility Map
German-language web app showing travel times to closest maternity ward
"""

import json
import math
import os
import threading
import time
import requests
from datetime import datetime
from flask import Flask, render_template, jsonify, request
import sqlite3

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

# OSRM travel time calculation
OSRM_STATUS = {
    'running': False,
    'progress': 0,
    'total': 0,
    'completed': False,
    'error': None
}

def get_osrm_travel_time(lat1, lon1, lat2, lon2):
    """Get actual travel time from OSRM"""
    try:
        url = f"http://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=false"
        resp = requests.get(url, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if data.get('routes'):
                duration_sec = data['routes'][0]['duration']
                return round(duration_sec / 60, 1)  # Convert to minutes
    except Exception as e:
        pass
    return None

def calculate_osrm_times_background():
    """Background task to calculate OSRM travel times for all municipalities"""
    global OSRM_STATUS, MUNICIPALITIES
    
    OSRM_STATUS['running'] = True
    OSRM_STATUS['completed'] = False
    OSRM_STATUS['error'] = None
    OSRM_STATUS['total'] = len(MUNICIPALITIES)
    OSRM_STATUS['progress'] = 0
    
    try:
        updated_munis = []
        for i, muni in enumerate(MUNICIPALITIES):
            # Pre-filter: only check nearest 5 wards by straight-line distance
            wards_with_dist = []
            for ward in MATERNITY_WARDS:
                if 'lat' not in ward or 'lon' not in ward:
                    continue
                dist = haversine(muni['lat'], muni['lon'], ward['lat'], ward['lon'])
                wards_with_dist.append((ward, dist))
            
            # Sort by distance and take top 5
            wards_with_dist.sort(key=lambda x: x[1])
            nearest_wards = wards_with_dist[:5]
            
            # Find nearest ward by actual OSRM time
            min_time = float('inf')
            nearest_id = None
            
            for ward, _ in nearest_wards:
                # Get OSRM time
                osrm_time = get_osrm_travel_time(
                    muni['lat'], muni['lon'],
                    ward['lat'], ward['lon']
                )
                
                if osrm_time and osrm_time < min_time:
                    min_time = osrm_time
                    nearest_id = ward['id']
                
                # Rate limit: be nice to the public OSRM server
                time.sleep(0.05)
            
            updated_muni = muni.copy()
            if nearest_id and min_time < float('inf'):
                updated_muni['osrm_time_min'] = min_time
                updated_muni['osrm_nearest_ward'] = nearest_id
            
            updated_munis.append(updated_muni)
            OSRM_STATUS['progress'] = i + 1
            
            # Save progress periodically
            if (i + 1) % 100 == 0:
                with open('data/municipalities_osrm_partial.json', 'w', encoding='utf-8') as f:
                    json.dump(updated_munis, f, ensure_ascii=False)
        
        # Save final results
        with open('data/municipalities_osrm.json', 'w', encoding='utf-8') as f:
            json.dump(updated_munis, f, ensure_ascii=False, indent=2)
        
        # Update in-memory data
        MUNICIPALITIES = updated_munis
        
        OSRM_STATUS['completed'] = True
        
    except Exception as e:
        OSRM_STATUS['error'] = str(e)
    finally:
        OSRM_STATUS['running'] = False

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
    
    # Calculate new travel times
    results = []
    for m in MUNICIPALITIES:
        min_dist = float('inf')
        nearest = None
        for w in active_wards:
            if 'lat' in w and 'lon' in w:
                dist = haversine(m['lat'], m['lon'], w['lat'], w['lon'])
                if dist < min_dist:
                    min_dist = dist
                    nearest = w['id']
        
        time_min = round(estimate_travel_time(min_dist), 0)
        results.append({
            'gkz': m['gkz'],
            'name': m['name'],
            'population': m['population'],
            'women_15_44': m.get('women_15_44', 0),
            'expected_births': m.get('expected_births', 0),
            'lat': m['lat'],
            'lon': m['lon'],
            'nearest_ward': nearest,
            'distance_km': round(min_dist, 1),
            'time_min': time_min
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
    
    # Get list of municipalities with longest travel times (for display)
    sorted_results = sorted(results, key=lambda x: -x['time_min'])
    worst_municipalities = [
        {'name': r['name'], 'time_min': r['time_min'], 'population': r['population']}
        for r in sorted_results[:10]
    ]
    
    # Municipalities newly above 45 min threshold
    above_45_list = [
        {'name': r['name'], 'time_min': r['time_min'], 'population': r['population']}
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

@app.route('/api/ward_stats', methods=['POST'])
def ward_stats():
    """Calculate statistics for each ward using gravity model.
    
    Uses a gravity model where attraction = beds / distance^beta.
    This distributes births proportionally based on both hospital size
    and proximity, reflecting real-world patient behavior.
    """
    data = request.json
    closed_wards = set(data.get('closed_wards', []))
    
    # Filter active wards
    active_wards = [w for w in MATERNITY_WARDS if w['id'] not in closed_wards]
    
    # Initialize ward statistics
    ward_data = {w['id']: {
        'women_15_44': 0,
        'expected_births': 0,
        'municipalities': [],
        'max_time': 0
    } for w in active_wards}
    
    # Calculate gravity-weighted distribution for each municipality
    for m in MUNICIPALITIES:
        shares = calculate_gravity_shares(m, active_wards)
        women = m.get('women_15_44', 0)
        births = m.get('expected_births', 0)
        
        # Find primary ward (highest share) for constituency mapping
        if shares:
            primary_ward = max(shares.keys(), key=lambda k: shares[k])
            
            # Calculate travel time to primary ward
            ward = next((w for w in active_wards if w['id'] == primary_ward), None)
            if ward and 'lat' in ward:
                dist = haversine(m['lat'], m['lon'], ward['lat'], ward['lon'])
                time_min = round(estimate_travel_time(dist), 0)
                
                # Add to primary ward's constituency
                ward_data[primary_ward]['municipalities'].append(m['gkz'])
                ward_data[primary_ward]['max_time'] = max(
                    ward_data[primary_ward]['max_time'], time_min
                )
        
        # Distribute women and births by gravity shares
        for ward_id, share in shares.items():
            ward_data[ward_id]['women_15_44'] += women * share
            ward_data[ward_id]['expected_births'] += births * share
    
    # Build response
    result = {}
    for ward in active_wards:
        wid = ward['id']
        wd = ward_data[wid]
        
        result[wid] = {
            'ward_name': ward['name'],
            'beds': ward['beds'],
            'municipality_count': len(wd['municipalities']),
            'municipalities': wd['municipalities'],
            'total_women_15_44': round(wd['women_15_44']),
            'expected_births_year': round(wd['expected_births']),
            'max_travel_time': wd['max_time'],
            'births_per_bed': round(wd['expected_births'] / ward['beds'], 1) if ward['beds'] > 0 else 0
        }
    
    return jsonify(result)

@app.route('/api/osrm/start', methods=['POST'])
def start_osrm_calculation():
    """Start background OSRM calculation"""
    if OSRM_STATUS['running']:
        return jsonify({'error': 'Calculation already running'}), 400
    
    thread = threading.Thread(target=calculate_osrm_times_background)
    thread.daemon = True
    thread.start()
    
    return jsonify({'status': 'started'})

@app.route('/api/osrm/status')
def osrm_status():
    """Get OSRM calculation status"""
    return jsonify(OSRM_STATUS)

if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=8000, debug=True)
