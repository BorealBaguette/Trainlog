import csv
import json
from collections import defaultdict

# Flight category definitions
FLIGHT_CATEGORIES = {
    "short_regional": {
        "distance_km_max": 560
    },
    "regional": {
        "distance_km_min": 560,
        "distance_km_max": 1300
    },
    "short_haul": {
        "distance_km_min": 1300,
        "distance_km_max": 1900
    },
    "medium_haul": {
        "distance_km_min": 1900,
        "distance_km_max": 5600
    },
    "long_haul": {
        "distance_km_min": 5600
    }
}

# Codes with no row of their own that fly as another code's aircraft: family-generic
# codes (B73X, A330…), sub-variants of the same airframe (AT72/AT73 → ATR 72-500,
# E75S short-wing E175, MD-81/83 → MD-82) and codes once used in this table (M21).
# Only the same aircraft — a type with no data of its own keeps the per-category
# default rather than borrow another one's figure.
ALIASES = {
    "A330": "A333", "A340": "A343", "A350": "A359", "A380": "A388",
    "B717": "B712", "B727": "B722", "B73X": "B738", "B747": "B744", "B757": "B752",
    "B767": "B763", "B777": "B772", "B77E": "B772", "B787": "B788", "BCSX": "BCS3",
    "AT72": "AT75", "AT73": "AT75", "AT7X": "AT75",
    "E175": "E75L", "E75S": "E75L", "E45X": "E145",
    "MD80": "MD82", "MD81": "MD82", "MD83": "MD82",
    "M21": "MC23",
    # IATA codes and other spellings users type
    "321": "A321", "737": "B738", "738": "B738", "757": "B752", "767": "B763",
    "777": "B772", "77W": "B77W", "787": "B788", "B707": "B703", "B73C": "B733",
    "A220": "BCS3", "A300": "A306", "A312": "A310", "A313": "A310", "A32N": "A20N",
    "BA46": "B462", "DH3": "DH8C", "E75": "E75L",
}


def process_aircraft_data(csv_filename):
    """
    Read aircraft data and create simplified JSON with CO2 emissions per seat per km.
    
    CO2 Calculation: Fuel_Burn_kg_km * 3.15 / Seats = CO2_per_seat_kg_km
    
    Args:
        csv_filename (str): Path to the CSV file
    
    Returns:
        dict: JSON with ICAO codes as keys, flight categories with averaged CO2 values
    """
    aircraft_data = defaultdict(lambda: defaultdict(list))
    
    try:
        with open(csv_filename, 'r', encoding='utf-8') as file:
            reader = csv.DictReader(file)
            
            for row in reader:
                flight_category = row['Flight_Category'].lower().replace('_', '_')
                icao_code = row['ICAO_Code']
                seats = int(row['Seats'])
                fuel_burn_kg_km = float(row['Fuel_Burn_kg_km'])
                
                # Calculate CO2 emissions per seat per km
                co2_per_seat_kg_km = (fuel_burn_kg_km * 3.15) / seats
                
                # Add to aircraft data
                aircraft_data[icao_code][flight_category].append(co2_per_seat_kg_km)
    
    except FileNotFoundError:
        print(f"Error: File '{csv_filename}' not found.")
        return {}
    except Exception as e:
        print(f"Error processing file: {e}")
        return {}
    
    # Convert to regular dict and average values
    result = {}
    for icao_code, categories in aircraft_data.items():
        result[icao_code] = {}
        category_values = []
        
        for category, values in categories.items():
            # Calculate average of all values for this aircraft/category combination
            average_co2 = sum(values) / len(values)
            result[icao_code][category] = round(average_co2, 4)
            category_values.append(average_co2)
        
        # Add fallback average of all categories
        if category_values:
            overall_average = sum(category_values) / len(category_values)
            result[icao_code]['all'] = round(overall_average, 4)
    
    return result

def save_json(data, output_filename):
    """Save data to JSON file with proper formatting."""
    try:
        with open(output_filename, 'w', encoding='utf-8') as file:
            json.dump(data, file, indent=2, ensure_ascii=False)
        print(f"JSON data successfully saved to '{output_filename}'")
    except Exception as e:
        print(f"Error saving JSON file: {e}")

def print_summary(data):
    """Print a summary of the processed data."""
    total_aircraft = len(data)
    all_values = []
    
    for icao_code, categories in data.items():
        for category, value in categories.items():
            if category != 'all':  # Don't include 'all' in statistics
                all_values.append(value)
    
    print(f"\nSummary:")
    print(f"- Total unique aircraft (ICAO codes): {total_aircraft}")
    print(f"- Total aircraft/category combinations: {len(all_values)}")
    
    if all_values:
        min_co2 = min(all_values)
        max_co2 = max(all_values)
        avg_co2 = sum(all_values) / len(all_values)
        print(f"- CO2 per seat per km range: {min_co2:.4f} - {max_co2:.4f} kg")
        print(f"- Average CO2 per seat per km: {avg_co2:.4f} kg")

def main():
    """Main function to process the aircraft data."""
    csv_file = "aircraft_emissions.csv"
    json_file = "aircraft_emissions.json"
    
    print("Processing aircraft fuel efficiency data...")
    
    # Process the CSV data
    aircraft_data = process_aircraft_data(csv_file)
    
    if not aircraft_data:
        print("No data processed. Please check the CSV file.")
        return
    
    # Create final output structure
    missing = {a: t for a, t in ALIASES.items() if t not in aircraft_data}
    if missing:
        print(f"Error: aliases pointing at codes with no data: {missing}")
        return
    shadowed = sorted(a for a in ALIASES if a in aircraft_data)
    if shadowed:
        print(f"Error: aliases that are also codes in the CSV: {shadowed}")
        return

    output_data = {
        "flight_categories": FLIGHT_CATEGORIES,
        "aircraft": aircraft_data,
        "aliases": ALIASES,
    }
    
    # Save to JSON
    save_json(output_data, json_file)
    
    # Print summary
    print_summary(aircraft_data)
    
    # Show example data
    print(f"\nExample data structure:")
    sample_icao = list(aircraft_data.keys())[0] if aircraft_data else None
    if sample_icao:
        print(f"{sample_icao}: {aircraft_data[sample_icao]}")

if __name__ == "__main__":
    main()