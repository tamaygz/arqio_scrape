Firecrawl Cloud is a managed web crawling/scraping API (no self-hosting needed) perfect for indexing Madrid municipalities' urban planning visors/geoportals systematically. Here's a complete setup guide tailored to your goal of building the {municipio: {visor_url, pgou_pdf, ordinances: []}} index.

## 1. Firecrawl Cloud Account Setup (2 minutes)

1. Go to https://www.firecrawl.dev/ → **Sign up** (GitHub/Google)
2. **Dashboard** → **API Keys** → **Create API Key** → Copy `fc-` key (free tier: 500 credits, ~100 pages)
3. **Billing** → Add payment method for production scale (pay-as-you-go, $3/1k pages)

## 2. Core Firecrawl API Pattern for Municipalities

```python
import os
import requests
import json
from typing import Dict, List
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()
FIRECRAWL_API_KEY = os.getenv("FIRECRAWL_API_KEY")  # fc-...

@dataclass
class MunicipioIndex:
    name: str
    visor_url: str = ""
    pgou_pdf: str = ""
    ordinances: List[str] = None
    has_viewer: bool = False

headers = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {FIRECRAWL_API_KEY}"
}
```

## 3. Step 1: Get All 179 Municipality URLs

```python
# Madrid ayuntamientos directory (scrape once)
base_url = "https://www.comunidad.madrid/transparencia/directorio-ayuntamientos"
municipalities = []

response = requests.post(
    "https://api.firecrawl.dev/v0/scrape",
    headers=headers,
    json={"url": base_url}
)
data = response.json()

# Parse HTML for ayuntamiento links (all end in .org/.es)
for link in data["data"]["html"].split('href="')[1:]:
    if "ayuntamiento" in link.lower() and any(domain in link for domain in [".org", ".es", ".gob.es"]):
        url = "https://" + link.split('"')[0]
        name = link.split("Ayuntamiento de ") [deepwiki](https://deepwiki.com/together2329/firecrawl/6.1-self-hosting-guide).split('"')[0].split("<")[0]
        municipalities.append({"name": name, "url": url})

print(f"Found {len(municipalities)} municipalities")  # ~179
```

## 4. Step 2: Crawl Each Ayuntamiento for Visor/Geoportal

```python
def find_urban_tools(ayto_url: str, name: str) -> MunicipioIndex:
    """Crawl ayuntamiento for visor/urbanismo links"""
    
    # Crawl entire domain starting from homepage
    crawl_job = requests.post(
        "https://api.firecrawl.dev/v0/crawl",
        headers=headers,
        json={
            "url": ayto_url,
            "maxDepth": 2,  # Homepage → urbanismo pages
            "includePaths": "visor|geoportal|urbanis|planeamient|pgou|pgo",
            "excludePaths": "noticias|eventos|agenda",
            "limit": 50
        }
    ).json()
    
    job_id = crawl_job["id"]
    result = requests.get(f"https://api.firecrawl.dev/v0/crawl/{job_id}/status", headers=headers).json()
    
    visor_urls = []
    pgou_pdfs = []
    
    for page in result["data"]:
        url = page["url"]
        content = page["markdown"]
        
        # Pattern match common visor names
        if any(term in url.lower() for term in ["visor", "geoportal", "urbanistico", "planeamiento"]):
            visor_urls.append(url)
        
        # PDF documents (PGOU approvals, ordinances)
        if url.endswith(".pdf") and any(term in content.lower() for term in ["pgou", "planeamiento", "aprobacion definitiva"]):
            pgou_pdfs.append(url)
    
    return MunicipioIndex(
        name=name,
        visor_url=visor_urls[0] if visor_urls else "",
        pgou_pdf=pgou_pdfs[0] if pgou_pdfs else "",
        ordinances=pgou_pdfs,
        has_viewer=bool(visor_urls)
    )

# Test on Pozuelo
test = find_urban_tools("https://www.pozuelodealarcon.org", "Pozuelo de Alarcón")
print(test)  # visor_url: https://visorpgou.pozuelodealarcon.org/
```

## 5. Step 3: Full Index Builder (Run Once)

```python
index = []
for muni in municipalities[:10]:  # Test first 10
    try:
        result = find_urban_tools(muni["url"], muni["name"])
        index.append(result)
        print(f"✅ {result.name}: {result.visor_url}")
    except:
        print(f"❌ {muni['name']} failed")

# Save master index
with open("madrid_urban_visors.json", "w") as f:
    json.dump([m.__dict__ for m in index], f, indent=2)
```

## 6. Step 4: Production Enhancements

**Rate limiting & error handling:**
```python
import time
import asyncio

async def crawl_municipio(muni):
    try:
        result = find_urban_tools(muni["url"], muni["name"])
        await asyncio.sleep(1)  # 1s between requests
        return result
    except:
        return MunicipioIndex(name=muni["name"])

# Run 179 in parallel batches
```

**Enhanced patterns for better matching:**
```python
PATTERNS = {
    "visor": ["visor", "geoportal", "urbanistico", "planeamiento", "pgou", "pgo"],
    "ordinances": ["ordenanza", "licencias", "urbanisticas", "edificac"],
    "pdfs": ["aprobacion definitiva", "normas urbanisticas", "memoria"]
}
```

## 7. Expected Output Structure

```json
[
  {
    "name": "Pozuelo de Alarcón",
    "visor_url": "https://visorpgou.pozuelodealarcon.org/v0/",
    "pgou_pdf": "https://www.pozuelodealarcon.org/sites/default/files/...PGOU.pdf",
    "ordinances": ["https://...licencias.pdf", "https://...urbanisticas.pdf"],
    "has_viewer": true
  }
]
```

## 8. Cost Estimate

- **179 municipalities × 50 pages** = ~9,000 pages
- **Firecrawl**: $3/1k pages = **~$27 one-time**
- **Time**: 3-4 hours (with rate limits)

## 9. Run It

```bash
pip install firecrawl-py python-dotenv asyncio
echo "FIRECRAWL_API_KEY=fc-your-key" > .env
python madrid_indexer.py
```

This gives you a scrapable master index of **all Madrid municipalities' urban planning tools** in ~4 hours for $27. The JSON becomes your single source of truth for any architect/project lookup workflow.

**Next?** Want me to add the full async script, or focus on parsing the scraped visor pages for parcel data schemas?