#!/usr/bin/env python3
"""
Austrian Maternity Ward Accessibility Map
German-language web app showing travel times to closest maternity ward
"""

import json
import math
import os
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

@app.route('/')
def index():
    return render_template('index.html')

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
            'total_wards': len(MATERNITY_WARDS)
        }
    })

@app.route('/api/closure_stats')
def closure_stats():
    """Return statistics on closure attempts"""
    return jsonify(get_closure_stats())

if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=8000, debug=True)
