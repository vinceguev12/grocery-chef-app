import json
import os
import urllib.request
import urllib.parse
import base64
import boto3 
from concurrent.futures import ThreadPoolExecutor, as_completed

# --- 0. CLAUDE CHEF (RECIPE & LIST GENERATOR) ---
def ask_claude_for_ingredients(user_query):
    """
    Asks Claude (AWS Bedrock) for a Recipe AND a Shopping List.
    """
    try:
        # Force region to us-east-1 (where Claude usually lives)
        client = boto3.client("bedrock-runtime", region_name="us-east-1")

        # 1. The Prompt: Ask for structured JSON
        system_prompt = """You are a professional chef.
        1. Create a delicious recipe based on the user's request.
        2. Extract a shopping list of 5-8 essential ingredients to buy.
        3. Return ONLY valid JSON in this format:
        {
            "recipe": {
                "title": "Recipe Title",
                "time": "30 mins",
                "ingredients": ["1 cup Flour", "2 Eggs"],
                "steps": ["Step 1...", "Step 2..."]
            },
            "shopping_list": ["Flour", "Eggs", "Milk"]
        }
        NO text before or after the JSON."""
        
        user_prompt = f"Create a recipe for: {user_query}"

        # 2. The Payload
        body = json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1000,
            "system": system_prompt,
            "messages": [{"role": "user", "content": [{"type": "text", "text": user_prompt}]}]
        })

        # 3. Call Bedrock
        response = client.invoke_model(modelId="anthropic.claude-3-haiku-20240307-v1:0", body=body)
        response_body = json.loads(response.get("body").read())
        
        # 4. Parse Result
        json_text = response_body["content"][0]["text"]
        return json.loads(json_text)

    except Exception as e:
        # Fallback if Claude fails
        print(f"Claude Error: {e}")
        return {
            "recipe": None,
            "shopping_list": [user_query] # Just search the raw query
        }

# --- 1. PRODUCT VALIDATOR (Strict Mode) ---
def is_valid_product(user_query, product_title, price):
    """
    Filters out junk results (toys, decor, expensive items).
    """
    if price > 40.00: return False
    query_lower = user_query.lower()
    title_lower = product_title.lower()
    
    # Green Light Words
    grocery_terms = ["dozen", "12ct", "grade a", "large", "gallon", "quart", "pint", "oz", "lb", "organic", "pack", "bag", "loaf", "slice", "bunch", "fresh", "frozen"]
    is_clearly_grocery = any(t in title_lower for t in grocery_terms)

    # Strict check for basic items
    basics = ["egg", "eggs", "milk", "bread", "butter", "soda", "coke", "water"]
    clean_query = query_lower.strip().rstrip('s')
    if clean_query in [b.rstrip('s') for b in basics]:
        if not is_clearly_grocery: return False

    # Red Light Words
    banned = ["stand", "holder", "cooker", "slicer", "sandwich", "toy", "decor", "village", "ceramic", "painted", "candy", "sweet", "shirt", "costume"]
    for word in banned:
        if word in title_lower and word not in query_lower:
            if not is_clearly_grocery: return False

    return True

# --- 2. STORE DISCOVERY (Google Maps) ---
def find_nearby_stores(location):
    SERP_KEY = os.environ.get('SERP_API_KEY')
    if not SERP_KEY: return ["Walmart", "Target"]
    try:
        url = f"https://serpapi.com/search.json?engine=google_maps&q={urllib.parse.quote('Grocery Stores in ' + location)}&type=search&api_key={SERP_KEY}"
        with urllib.request.urlopen(url) as response:
            data = json.load(response)
            stores = []
            seen = set()
            for p in data.get('local_results', []):
                name = p.get('title', '').split(' Supercenter')[0]
                if name and name not in seen:
                    stores.append(name)
                    seen.add(name)
                if len(stores) >= 5: break
            return stores if stores else ["Walmart", "Target"]
    except: return ["Walmart", "Target"]

# --- 3. KROGER CHECKER (Official API) ---
def check_kroger(item, location, token):
    if not token: return {"store": "Kroger", "price_raw": 999}
    try:
        # Find Store
        zip_c = location if location.isdigit() else "45202"
        req = urllib.request.Request(f"https://api.kroger.com/v1/locations?filter.zipCode.near={zip_c}&filter.limit=1", headers={'Authorization': f'Bearer {token}'})
        with urllib.request.urlopen(req) as r:
            loc_data = json.load(r)
            store_id = loc_data['data'][0]['locationId']
            store_name = loc_data['data'][0]['chain']

        # Search Product
        req = urllib.request.Request(f"https://api.kroger.com/v1/products?filter.term={urllib.parse.quote(item)}&filter.limit=5&filter.locationId={store_id}", headers={'Authorization': f'Bearer {token}'})
        with urllib.request.urlopen(req) as r:
            data = json.load(r)
            for p in data.get('data', []):
                price = p['items'][0]['price']['regular'] if p.get('items') else 999
                title = p.get('description')
                
                # Get Image
                img_url = ""
                for img in p.get('images', []):
                    for size in img.get('sizes', []):
                        if size['size'] == 'medium': img_url = size['url']
                
                if is_valid_product(item, title, float(price)):
                    return {
                        "store": f"{store_name} (Official)",
                        "product": title,
                        "price_display": f"${price}",
                        "price_raw": float(price),
                        "image": img_url
                    }
        return {"store": store_name, "note": "Not found", "price_raw": 999}
    except Exception as e: return {"store": "Kroger", "error": str(e), "price_raw": 999}

# --- 4. GOOGLE SHOPPING CHECKER ---
def check_google(item, store, location):
    SERP_KEY = os.environ.get('SERP_API_KEY')
    if not SERP_KEY: return {"store": store, "price_raw": 999}
    try:
        url = f"https://serpapi.com/search.json?engine=google_shopping&q={urllib.parse.quote(item + ' at ' + store)}&location={urllib.parse.quote(location)}&api_key={SERP_KEY}&num=5"
        with urllib.request.urlopen(url) as response:
            data = json.load(response)
            for best in data.get('shopping_results', []):
                price_str = best.get('price', '$0.00')
                try: price_val = float(price_str.replace('$', '').replace(',', '').split(' ')[0])
                except: price_val = 999
                
                if is_valid_product(item, best.get('title'), price_val):
                    return {
                        "store": store,
                        "product": best.get('title'),
                        "price_display": price_str,
                        "price_raw": price_val,
                        "image": best.get('thumbnail')
                    }
            return {"store": store, "note": "Not found", "price_raw": 999}
    except: return {"store": store, "price_raw": 999}

# --- 5. ORCHESTRATOR (Runs Price War for ONE item) ---
def find_cheapest_for_item(item, stores, location, kroger_token):
    results = []
    kroger_brands = ["kroger", "mariano", "ralphs", "fry's", "smith's", "food4less", "dillons"]
    
    with ThreadPoolExecutor() as executor:
        futures = []
        for store in stores:
            # Route to correct API
            if any(b in store.lower() for b in kroger_brands):
                futures.append(executor.submit(check_kroger, item, location, kroger_token))
            else:
                futures.append(executor.submit(check_google, item, store, location))
        results = [f.result() for f in futures]

    valid = [r for r in results if r['price_raw'] < 900]
    winner = min(valid, key=lambda x: x['price_raw']) if valid else None
    
    return {
        "item_name": item,
        "winner": winner,
        "all_prices": results
    }

# --- 6. MAIN HANDLER ---
def lambda_handler(event, context):
    inputs = event
    if 'body' in event:
        try: inputs = json.loads(event['body'])
        except: pass

    # Get inputs
    raw_input = inputs.get('items', inputs.get('item', 'Milk'))
    location = inputs.get('location', '60640')
    mode = inputs.get('mode', 'auto') # 'chef', 'list', or 'auto'
    
    shopping_list = []
    recipe_data = None

    # --- A. MODE ROUTING ---
    if mode == 'chef':
        # 👨‍🍳 Chef Mode: Ask Claude for Recipe + List
        claude_result = ask_claude_for_ingredients(raw_input)
        if isinstance(claude_result, dict) and "shopping_list" in claude_result:
            shopping_list = claude_result["shopping_list"]
            recipe_data = claude_result.get("recipe")
        else:
            shopping_list = [raw_input] # Fallback

    elif mode == 'list':
        # 📝 List Mode: Split commas
        if isinstance(raw_input, str):
            shopping_list = [x.strip() for x in raw_input.split(',')]
        else:
            shopping_list = raw_input
            
    else:
        # 🤖 Auto/Legacy Mode
        if isinstance(raw_input, str):
            if "," in raw_input:
                shopping_list = [x.strip() for x in raw_input.split(',')]
            else:
                # Guess if it's a recipe request
                if len(raw_input.split()) > 2 and ("ingredients" in raw_input.lower() or "for" in raw_input.lower()):
                    claude_result = ask_claude_for_ingredients(raw_input)
                    if isinstance(claude_result, dict) and "shopping_list" in claude_result:
                        shopping_list = claude_result["shopping_list"]
                        recipe_data = claude_result.get("recipe")
                    else:
                        shopping_list = [raw_input]
                else:
                    shopping_list = [raw_input]
        else:
            shopping_list = raw_input

    # --- B. PREP STORES & TOKENS ---
    # 1. Find Stores
    stores_to_check = find_nearby_stores(location)
    kroger_brands = ["kroger", "mariano", "ralphs", "fry's", "smith's", "food4less"]
    if not any(b in s.lower() for s in stores_to_check for b in kroger_brands):
        stores_to_check.append("Kroger")

    # 2. Get Kroger Token
    kroger_token = None
    CLIENT_ID = os.environ.get('KROGER_ID')
    CLIENT_SECRET = os.environ.get('KROGER_SECRET')
    if CLIENT_ID and CLIENT_SECRET:
        try:
            auth = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            req = urllib.request.Request("https://api.kroger.com/v1/connect/oauth2/token", 
                                         data="grant_type=client_credentials&scope=product.compact".encode(), 
                                         headers={'Authorization': f'Basic {auth}', 'Content-Type': 'application/x-www-form-urlencoded'}, method='POST')
            with urllib.request.urlopen(req) as r: kroger_token = json.load(r)['access_token']
        except: pass

    # --- C. EXECUTE PRICE SEARCH ---
    final_results = []
    with ThreadPoolExecutor() as executor:
        # Map item -> Future
        future_to_item = {executor.submit(find_cheapest_for_item, item, stores_to_check, location, kroger_token): item for item in shopping_list}
        
        for future in as_completed(future_to_item):
            final_results.append(future.result())

    # --- D. RETURN RESPONSE ---
    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "application/json",
        },
        "body": json.dumps({
            "location": location,
            "recipe": recipe_data, # Will be null if in List Mode
            "results": final_results
        })
    }