import urllib.parse
import re
from backend.services.seo_head import inject_seo_head
import os
import json
import time
from backend.services.site_design_system import resolve_site_design, build_design_prompt_directive, build_runtime_effects
import html as _html
from backend.services.web_security import safe_http_url
from backend.services.prospect_optout import prospect_footer

# ─── Provider fallback chain ──────────────────────────────────────────────────
# Primary/fallback order:
# Gemini 3.8 Flash -> OpenAI GPT-5.6 Luna -> Mistral Large -> Mistral Small
# Failed providers are cached for the LocalPulseManager lifetime, so one quota
# or unavailable-model response is not retried by every agent in the same run.

PROVIDERS = [
    {"name": "gemini-3.8-flash", "type": "gemini", "model": "gemini-3.8-flash"},
    {"name": "openai-gpt-5.6-luna", "type": "openai", "model": "gpt-5.6-luna"},
    {"name": "mistral-large", "type": "mistral", "model": "mistral-large-latest"},
    {"name": "mistral-small", "type": "mistral", "model": "mistral-small-latest"},
]

PROVIDERS_TEXT = list(PROVIDERS)

# ─── Sections & design par secteur ────────────────────────────────────────────
SECTOR_PROFILES = {
    "restaurant": {
        "label": "Restaurant / Brasserie",
        "hint": "luxury-dining : ambiance chaleureuse, tons ambrés ou rouges profonds sur fond sombre, typographies serif élégantes",
        "sections": ["hero", "about", "menu", "gallery", "testimonials", "hours_map", "contact"],
        "special_instructions": """- Section MENU : 4 onglets (Entrées / Plats / Desserts / Boissons) avec prix.
- Bouton RÉSERVATION proéminent dans le hero.
- Section GALERIE grille 3 colonnes : plats + ambiance salle.""",
        "cta_primary": "Réserver une table",
        "cta_secondary": "Voir la carte",
    },
    "cafe": {
        "label": "Café / Boulangerie / Pâtisserie",
        "hint": "cozy-artisan : tons beige, moka, crème, chaleureux et artisanal. Pour une boulangerie : mise en valeur des pains artisanaux, viennoiseries et pâtisseries maison.",
        "sections": ["hero", "menu", "ambiance_gallery", "about", "testimonials", "hours_map", "contact"],
        "special_instructions": """- Si boulangerie/pâtisserie : Section CARTE avec catégories Pains, Viennoiseries, Pâtisseries, Sandwichs + prix.
- Si café : boissons chaudes, froides, snacks avec prix.
- Section AMBIANCE/GALERIE : 3 photos en mosaïque de l'intérieur et des produits.
- Bouton "Commander" ou "Réserver" visible dans le hero.""",
        "cta_primary": "Voir notre carte",
        "cta_secondary": "Nous trouver",
    },
    "medical": {
        "label": "Médecin / Dentiste / Pharmacie",
        "hint": "clean-medical : blanc pur, vert menthe ou bleu ciel, typo sans-serif, rassurant",
        "sections": ["hero", "services", "team", "certifications", "testimonials", "appointment", "hours_map"],
        "special_instructions": """- Section SERVICES : cartes avec icône médicale et description.
- Section ÉQUIPE : photo, nom, spécialité.
- Formulaire RENDEZ-VOUS : Nom, Tel, Date, Motif.""",
        "cta_primary": "Prendre rendez-vous",
        "cta_secondary": "Nos spécialités",
    },
    "automotive": {
        "label": "Garage / Carrosserie / Concessionnaire",
        "hint": "industrial-bold : gris acier, orange électrique, robustesse et expertise",
        "sections": ["hero", "services", "certifications", "gallery", "testimonials", "estimate_form", "hours_map"],
        "special_instructions": """- Section PRESTATIONS : services avec icône et fourchette de prix.
- Formulaire DEVIS : véhicule, prestation, coordonnées.""",
        "cta_primary": "Demander un devis",
        "cta_secondary": "Nos prestations",
    },
    "beauty": {
        "label": "Salon de beauté / Coiffeur / Spa",
        "hint": "modern-beauty : rose nude, beige doré, blanc cassé, élégance féminine et premium",
        "sections": ["hero", "services_menu", "gallery", "team", "testimonials", "booking", "hours_map"],
        "special_instructions": """- Section SOINS : tableau avec nom, durée et prix.
- Section GALERIE : grid 2×3 avec réalisations.
- Bouton RÉSERVATION très visible.""",
        "cta_primary": "Réserver ma séance",
        "cta_secondary": "Nos soins",
    },
    "professional": {
        "label": "Avocat / Expert-comptable / Agence",
        "hint": "executive-trust : marine foncé, blanc, touches dorées, sérieux et confiance",
        "sections": ["hero", "expertise", "team", "process", "testimonials", "contact", "hours_map"],
        "special_instructions": """- Section DOMAINES D'EXPERTISE : cartes avec icône et description.
- Section PROCESSUS : étapes numérotées (Consultation → Analyse → Solution → Suivi).""",
        "cta_primary": "Consultation gratuite",
        "cta_secondary": "Notre expertise",
    },
    "retail": {
        "label": "Commerce / Boutique / Fleuriste",
        "hint": "vibrant-local : couleurs vives, accessible, convivial, ancrage local",
        "sections": ["hero", "featured_products", "promotions", "about", "testimonials", "hours_map", "contact"],
        "special_instructions": """- Section PRODUITS PHARES : 6 cartes avec photo, nom et prix.
- Section PROMOTIONS : bandeau accrocheur avec offre du moment.""",
        "cta_primary": "Découvrir la boutique",
        "cta_secondary": "Nos promotions",
    },
    "generic": {
        "label": "Commerce local",
        "hint": "universal-modern : bleu professionnel, blanc, sobre et rassurant",
        "sections": ["hero", "about", "services", "testimonials", "hours_map", "contact"],
        "special_instructions": "Sections standards avec accent sur le savoir-faire local et la proximité.",
        "cta_primary": "Nous contacter",
        "cta_secondary": "Nos services",
    },
    "transport": {
        "label": "Taxi",
        "hint": "transport-pro : jaune et noir sobres, réservation et disponibilité mises en avant",
        "sections": ["hero", "services", "about", "testimonials", "hours_map", "contact"],
        "special_instructions": "Services listés par type de course (aéroport, médical, longue distance) avec zone desservie. Mettre en avant la disponibilité et la réservation par téléphone.",
        "cta_primary": "Réserver une course",
        "cta_secondary": "Nos trajets",
    },
    "artisan": {
        "label": "Artisan",
        "hint": "artisan-home : bleu acier, blanc, preuve et confiance locale",
        "sections": ["hero", "services", "about", "testimonials", "hours_map", "contact"],
        "special_instructions": "Services listés par prestation avec zone d'intervention. Mettre en avant la réactivité, les délais et le devis gratuit si mentionné dans les données.",
        "cta_primary": "Demander un devis",
        "cta_secondary": "Nos prestations",
    },
    "lodging": {
        "label": "Hébergement / Hôtel / Hébergement insolite",
        "hint": "immersive-getaway : tons naturels (vert forêt, terracotta, crème) ou nocturnes étoilés selon le concept, typographie chaleureuse, grandes photos pleine largeur qui vendent l'expérience plus que le bâtiment",
        "sections": ["hero", "experience", "gallery", "amenities", "testimonials", "hours_map", "contact"],
        "special_instructions": """- Section EXPÉRIENCE : décrire ce que vit le client (pas juste "une chambre") — s'appuyer sur le nom du commerce et les avis clients pour identifier le concept exact (bulle, cabane, yourte, chambre classique...).
- Section GALERIE : grande place aux photos immersives (extérieur + intérieur + vue).
- Section ÉQUIPEMENTS : wifi, parking, petit-déjeuner, animaux, etc. avec icônes.
- Bouton RÉSERVATION très visible dans le hero et en sticky mobile.""",
        "cta_primary": "Réserver mon séjour",
        "cta_secondary": "Découvrir l'expérience",
    },
}

SECTOR_UNSPLASH = {
    "restaurant": [
        "https://images.unsplash.com/photo-1414235077428-338989a2e8c0?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1546833998-877b37c2e5c6?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1551632436-cbf8dd35adfa?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1565299624946-b28f40a0ae38?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1559847844-5315695dadae?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1424847651672-bf20a4b0982b?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1600891964599-f61ba0e24092?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1504674900247-0877df9cc836?w=900&auto=format&fit=crop",
    ],
    "cafe": [
        "https://images.unsplash.com/photo-1509042239860-f550ce710b93?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1495474472287-4d71bcdd2085?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1509440159596-0249088772ff?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1555507036-ab1f4038808a?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1442512595331-e89e73853f31?w=900&auto=format&fit=crop",
    ],
    "medical": [
        "https://images.unsplash.com/photo-1576091160399-112ba8d25d1d?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1579684385127-1ef15d508118?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1581056771107-24ca5f033842?w=900&auto=format&fit=crop",
    ],
    "automotive": [
        "https://images.unsplash.com/photo-1486262715619-67b85e0b08d3?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?w=900&auto=format&fit=crop",
    ],
    "beauty": [
        "https://images.unsplash.com/photo-1560066984-138dadb4c035?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1522337360788-8b13dee7a37e?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1596462502278-27bfdc403348?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1487412947147-5cebf100ffc2?w=900&auto=format&fit=crop",
    ],
    "professional": [
        "https://images.unsplash.com/photo-1454165804606-c3d57bc86b40?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1497366216548-37526070297c?w=900&auto=format&fit=crop",
    ],
    "retail": [
        "https://images.unsplash.com/photo-1441984904996-e0b6ba687e04?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1558769132-cb1aea458c5e?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1567401893414-76b7b1e5a7a5?w=900&auto=format&fit=crop",
    ],
    "generic": [
        "https://images.unsplash.com/photo-1556742049-0cfed4f6a45d?w=1400&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1497366811353-6870744d04b2?w=900&auto=format&fit=crop",
        "https://images.unsplash.com/photo-1521737604893-d14cc237f11d?w=900&auto=format&fit=crop",
    ],
}

SECTOR_FAL_PROMPTS = {
    "restaurant": [
        "Professional commercial photography of a warm Antillean restaurant dining room, round tables with white tablecloths, tropical flowers centerpiece, warm Caribbean evening light through wooden shutters, bois créole architecture details, photorealistic, 8k, professional DSLR, Martinique Caribbean atmosphere, no people, no text",
        "High-end food photography of an elegantly plated Creole gourmet main course, grilled fish with court-bouillon sauce, tropical vegetable garnish, restaurant plate, warm Caribbean sunlight from side window, shallow depth of field, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a Caribbean restaurant exterior at golden hour, colorful painted wooden facade, tropical plants framing the entrance, warm Antilles sunlight, inviting entrance, photorealistic, 8k, Martinique Caribbean atmosphere, no people, no text",
        "High-end food photography of a traditional Creole spread, accras de morue, boudin antillais, colombo, vibrant tropical colors, rustic wooden table, natural Caribbean daylight, sharp focus, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a French Caribbean bar counter, rum bottles display, tropical cocktails, colorful local decor, warm ambient lighting, photorealistic, 8k, Martinique Caribbean atmosphere, no people, no text",
        "High-end food photography of fresh tropical fruits and local produce display at a Caribbean restaurant, mangoes pineapples passion fruits, vibrant colors, natural daylight, photorealistic, 8k, no people, no text",
    ],
    "cafe": [
        "Professional commercial photography of a charming Caribbean café-boulangerie interior, colorful painted walls, local pastries display, warm morning tropical light through louvered windows, photorealistic, 8k, Martinique Caribbean atmosphere, no people, no text",
        "High-end food photography of a café au lait and coconut pastry on a colorful ceramic plate, tropical flowers beside, soft Caribbean morning light, shallow depth of field, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a French Caribbean bakery display window, golden croissants pain au chocolat coconut brioche, warm golden tropical light, mouth-watering presentation, photorealistic, 8k, no people, no text",
        "High-end product photography of artisan bread loaves and local sweet pastries on wooden Caribbean bakery shelves, warm rustic atmosphere, photorealistic, 8k, no people, no text",
    ],
    "medical": [
        "Professional commercial photography of a modern clean medical consultation office in Martinique, ergonomic desk, tropical plant in corner, soft natural Caribbean daylight through jalousie windows, reassuring professional atmosphere, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a bright modern Caribbean clinic waiting room, comfortable chairs, tropical plant, natural light, clean white walls, calming atmosphere, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a friendly Afro-Caribbean French doctor in white coat standing in a modern clinic corridor, professional smile, natural Caribbean light, photorealistic, 8k, no text",
    ],
    "automotive": [
        "Professional commercial photography of a modern automotive garage workshop in the French Caribbean, organized tool wall, clean epoxy floor, hydraulic lift, bright industrial LED lighting, photorealistic, 8k, Martinique Caribbean atmosphere, no people, no text",
        "Professional commercial photography of a Caribbean auto service center exterior, clean modern facade, tropical vegetation in background, sunny Caribbean day, photorealistic, 8k, no people, no text",
        "High-end commercial photography of professional automotive tools arranged on a pegboard in a Caribbean garage, orange and grey tones, sharp focus, photorealistic, 8k, no people, no text",
    ],
    "beauty": [
        "Professional commercial photography of a modern Caribbean beauty salon interior, colorful accents, styling stations with large mirrors, tropical flowers arrangement, warm flattering lighting, photorealistic, 8k, Martinique Caribbean atmosphere, no people, no text",
        "Professional commercial photography of an Afro-Caribbean French hairstylist working in an elegant salon, natural hair care products, warm professional lighting, photorealistic, 8k, no text",
        "High-end commercial photography of luxury natural hair care products and professional tools on a marble counter in a Caribbean salon, tropical flower decoration, soft natural light, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a spa treatment room in Martinique, white massage table, tropical orchids, bamboo accents, candles, soft diffused Caribbean light, zen atmosphere, photorealistic, 8k, no people, no text",
    ],
    "professional": [
        "Professional commercial photography of a modern Caribbean law office interior, dark wood bookshelves, leather chair, tropical plant, natural Caribbean daylight through jalousie windows, executive atmosphere, photorealistic, 8k, no people, no text",
        "Professional commercial photography of an Afro-Caribbean French professional in a business suit at a modern office desk in Martinique, confident posture, natural light, photorealistic, 8k, no text",
        "High-end commercial photography of professional business documents and fountain pen on a dark wood desk in a Caribbean office, leather agenda, warm focused light, photorealistic, 8k, no people, no text",
    ],
    "retail": [
        "Professional commercial photography of a bright Caribbean boutique interior, colorful wooden shelves with local products, warm tropical ambient lighting, vibrant Antillean decor, photorealistic, 8k, Martinique Caribbean atmosphere, no people, no text",
        "High-end product photography of local Caribbean products neatly arranged on a wooden shelf, natural tropical daylight from the side, shallow depth of field, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a welcoming French Caribbean local shop storefront, colorful painted facade, tropical plants framing entrance, sunny Caribbean day, photorealistic, 8k, no people, no text",
    ],
    "generic": [
        "Professional commercial photography of a modern professional local business interior in Martinique, clean organized space, warm Caribbean ambient light, tropical plant in corner, welcoming atmosphere, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a Caribbean local business storefront, colorful painted facade, tropical vegetation, sunny Caribbean day, welcoming entrance, photorealistic, 8k, no people, no text",
        "High-end commercial photography of a professional workspace in the French Antilles, modern furniture, natural Caribbean daylight through louvered windows, organized desk, photorealistic, 8k, no people, no text",
    ],
    "lodging": [
        "Professional commercial photography of a unique eco-lodge exterior in Martinique at golden hour, tropical vegetation, wooden deck, fairy lights, lush Caribbean nature, magical atmosphere, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a cozy Caribbean accommodation interior, premium bedding, warm amber lighting, tropical nature view through large open window, photorealistic, 8k, no people, no text",
        "High-end commercial photography of a private terrace at a boutique hotel in Martinique at dusk, comfortable rattan outdoor seating, tropical landscape and sea view, string lights, photorealistic, 8k, no people, no text",
        "Professional commercial photography of a tropical breakfast setup on a wooden deck in Martinique, local fruits mangoes passion fruit pineapple, fresh pastries, morning golden Caribbean light, lush garden view, photorealistic, 8k, no people, no text",
    ],
}

SECTOR_TYPE_MAP = {
    "restaurant": "restaurant", "meal_delivery": "restaurant",
    "meal_takeaway": "restaurant", "food": "restaurant",
    "bakery": "cafe", "cafe": "cafe", "bar": "cafe",           # bakery → café/boulangerie
    "pharmacy": "medical", "doctor": "medical", "hospital": "medical",
    "dentist": "medical", "physiotherapist": "medical", "veterinary_care": "medical",
    "car_repair": "automotive", "car_dealer": "automotive", "car_wash": "automotive",
    "beauty_salon": "beauty", "hair_care": "beauty", "spa": "beauty", "nail_salon": "beauty",
    "gym": "beauty", "fitness_center": "beauty",
    "real_estate_agency": "professional", "lawyer": "professional",
    "accountant": "professional", "insurance_agency": "professional",
    "store": "retail", "clothing_store": "retail", "shoe_store": "retail",
    "florist": "retail", "jewelry_store": "retail", "electronics_store": "retail",
    "supermarket": "retail", "convenience_store": "retail",
    "tobacco_store": "retail", "newsagent": "retail", "book_store": "retail",
    "hardware_store": "retail", "pet_store": "retail", "toy_store": "retail",
    "gift_shop": "retail", "stationery": "retail",
    # hébergement (hôtels, B&B, campings, hébergements insolites type bulles/dômes)
    # métiers artisans (auparavant tombés dans « generic »)
    "plumber": "artisan", "electrician": "artisan", "roofing_contractor": "artisan",
    "locksmith": "artisan", "painter": "artisan", "general_contractor": "artisan",
    "hvac_contractor": "artisan", "moving_company": "artisan",
    "taxi_stand": "transport",
    "lodging": "lodging", "hotel": "lodging", "motel": "lodging",
    "resort_hotel": "lodging", "extended_stay_hotel": "lodging",
    "guest_house": "lodging", "bed_and_breakfast": "lodging",
    "campground": "lodging", "rv_park": "lodging", "hostel": "lodging",
    "cottage": "lodging", "farmstay": "lodging", "inn": "lodging",
}


def _sanitize_json_strings(s: str) -> str:
    """Fix common LLM JSON issues: unescaped control chars inside string values."""
    result = []
    in_string = False
    escape_next = False
    for ch in s:
        if escape_next:
            result.append(ch)
            escape_next = False
        elif ch == '\\':
            result.append(ch)
            escape_next = True
        elif ch == '"':
            in_string = not in_string
            result.append(ch)
        elif in_string and ord(ch) < 0x20:
            # Escape ALL control characters inside strings (newline, tab, CR, etc.)
            if ch == '\n':
                result.append('\\n')
            elif ch == '\r':
                result.append('\\r')
            elif ch == '\t':
                result.append('\\t')
            else:
                result.append(f'\\u{ord(ch):04x}')
        else:
            result.append(ch)
    return ''.join(result)
    return ''.join(result)


SALES_EMAIL_SIGNATURE = "Bonne journée,\nLudovic\nFondateur — Pulse Locale PME"
SALES_EMAIL_MIN_WORDS = 60
SALES_EMAIL_MAX_WORDS = 260

# Règles partagées par les deux prompts d'email (génération complète et régénération seule).
SALES_EMAIL_RULES = """RÈGLES ABSOLUES :
- Aucun crochet [ ], aucune accolade { }, aucun placeholder : n'écris jamais "[Votre Nom]", "[Votre Société]", "[Votre Titre]" ou équivalent.
- Termine par ce bloc exact, et rien après :
Bonne journée,
Ludovic
Fondateur — Pulse Locale PME
- Interdit : "Cordialement" et toute autre formule de politesse hors de ce bloc.
- Aucun Markdown : pas de **gras**, pas de titres #, pas de liens [texte](url). Écris les URL en clair ou n'en écris pas.
- Aucun chiffre inventé : ne cite ni note, ni nombre d'avis, ni prix, ni pourcentage, sauf s'il figure mot pour mot dans les faits fournis.
- Ne donne aucun lien : la démo est ajoutée automatiquement après ton texte. Écris seulement "la démo ci-dessous".
- Aucun tarif, aucun prix, aucun symbole €.
- Aucune balise technique : pas de "EMAIL CONTENT", de "|", de JSON, de numéro de ligne."""

_SALES_EMAIL_SIGNOFF_RE = re.compile(
    r"^(?:bonne journée|belle journée|très cordialement|bien cordialement|cordialement|"
    r"bien à vous|bien à toi|respectueusement|sincèrement|à bientôt)\s*,?$", re.I)
_SALES_EMAIL_SIGNATURE_LINE_RE = re.compile(r"^(?:ludovic|fondateur\s*[—–-]\s*pulse-pme|pulse-pme)$", re.I)
_SALES_EMAIL_PRICE_RE = re.compile(r"€|\beuros?\b|\d\s*/\s*mois\b", re.I)
_SALES_EMAIL_ARTIFACT_RE = re.compile(
    r"EMAIL CONTENT|Gmail Draft|\||\*\*|\]\(|<[a-z/][^>]*>|(?m:^\s*#{1,6}\s)|"
    r"(?m:^\s*(?:L|LINE|LIGNE)\s*\d+\s*[:.\-)])", re.I)
_SALES_EMAIL_PLACEHOLDER_RE = re.compile(r"Votre\s+(?:Nom|Titre|Soci[ée]t[ée]|Num[ée]ro|Email)", re.I)


def _strip_sales_signoff(text: str) -> str:
    """Remove a trailing sign-off (plus up to 3 short name lines below it), returning the body only."""
    lines = (text or "").rstrip().split("\n")
    while lines:
        last = lines[-1].strip()
        if not last or _SALES_EMAIL_SIGNATURE_LINE_RE.match(last):
            lines.pop()
            continue
        break

    for idx in range(len(lines) - 1, max(len(lines) - 5, -1), -1):
        if _SALES_EMAIL_SIGNOFF_RE.match(lines[idx].strip()):
            tail = [ln.strip() for ln in lines[idx + 1:] if ln.strip()]
            if all(len(ln) <= 40 and not ln.endswith((".", "!", "?")) for ln in tail):
                lines = lines[:idx]
            break
    return "\n".join(lines).rstrip()


_NAME_SMALL_WORDS = {"de", "du", "des", "la", "le", "les", "et", "by", "à", "au", "aux", "en", "sur", "d", "l"}


def display_business_name(name: str) -> str:
    """Nom lisible dans un email : « ENZO HOTELS TRAPPES By KYRIAD » → « Enzo Hotels Trappes by Kyriad ».

    Seuls les noms écrits majoritairement en capitales sont retouchés ; un nom déjà soigné
    (« Chez Marcel », « L'Atelier du Pain ») est gardé tel quel.
    """
    name = re.sub(r"\s+", " ", (name or "").strip())
    letters = [c for c in name if c.isalpha()]
    if not letters or sum(c.isupper() for c in letters) / len(letters) < 0.7:
        return name
    words = []
    for i, word in enumerate(name.split(" ")):
        low = word.lower()
        if i and low in _NAME_SMALL_WORDS:
            words.append(low)
        else:
            # Capitalise chaque segment (« saint-jean » → « Saint-Jean », « l'atelier » → « L'Atelier »).
            word = re.sub(r"(^|[-'’])(\w)", lambda m: m.group(1) + m.group(2).upper(), low)
            if i and re.match(r"^[DL]['’]", word):  # « D'Anna » → « d'Anna » en milieu de nom
                word = word[0].lower() + word[1:]
            words.append(word)
    return " ".join(words)


def public_demo_url(business_id: str) -> str:
    """Page de démo publique du cockpit, utilisable avant le déploiement Vercel."""
    if not business_id:
        return ""
    base = (os.getenv("PUBLIC_BASE_URL") or os.getenv("FRONTEND_URL") or "https://pme-local-pulse.web.app").rstrip("/")
    return f"{base}/demo/{urllib.parse.quote(str(business_id), safe='')}"


# Bénéfice concret par secteur, utilisé dans l'email de secours (aucun chiffre, aucune promesse).
SECTOR_EMAIL_BENEFIT = {
    "lodging": "Un site dédié permet aux voyageurs qui vous trouvent sur Google de découvrir vos chambres "
               "et de réserver directement chez vous.",
    "restaurant": "Un site dédié permet aux clients qui vous trouvent sur Google de voir votre carte "
                  "et de réserver une table en un clic.",
    "cafe": "Un site dédié permet aux clients qui vous trouvent sur Google de voir ce que vous proposez "
            "et de passer vous voir.",
    "medical": "Un site clair permet aux patients qui vous cherchent sur Google de trouver vos horaires "
               "et de prendre rendez-vous facilement.",
    "beauty": "Un site à votre image permet aux clients qui vous trouvent sur Google de voir vos prestations "
              "et de réserver en un clic.",
    "automotive": "Un site clair permet aux automobilistes qui vous cherchent sur Google de voir vos services "
                  "et de vous appeler directement.",
    "artisan": "Un site clair permet aux particuliers qui cherchent un artisan sur Google de voir vos réalisations "
               "et de vous demander un devis.",
}
DEFAULT_EMAIL_BENEFIT = ("Un site dédié permet aux clients qui vous trouvent sur Google de comprendre "
                         "ce que vous proposez et de vous contacter en un clic.")

# Situation typique où le gérant ne peut pas décrocher, par secteur (exemples, aucun chiffre).
SECTOR_RECEPTIONIST_HOOK = {
    "artisan": "quand vous êtes sur un chantier",
    "beauty": "quand vous êtes en pleine prestation",
    "restaurant": "en plein coup de feu",
    "cafe": "quand il y a du monde au comptoir",
    "automotive": "quand vous avez les mains dans un moteur",
    "transport": "quand vous êtes au volant",
    "medical": "quand vous êtes en consultation",
    "lodging": "quand vous êtes occupé avec un client",
    "retail": "quand vous êtes occupé avec un client",
    "professional": "quand vous êtes en rendez-vous",
}
DEFAULT_RECEPTIONIST_HOOK = "quand vous êtes occupé"


def receptionist_ps(sector: str = "") -> str:
    """P.S. proposant la Réceptionniste IA offerte 30 jours, adapté au secteur (repli générique)."""
    hook = SECTOR_RECEPTIONIST_HOOK.get(sector or "", DEFAULT_RECEPTIONIST_HOOK)
    return ("P.S. Un appel manqué " + hook + ", c'est souvent un client qui appelle quelqu'un d'autre. "
            "Notre Réceptionniste IA répond à votre place, repère les urgences et vous envoie un SMS résumé. "
            "Elle est offerte 30 jours (jusqu'à 60 appels), sans engagement : répondez simplement à ce mail pour l'activer.")


_CLIENT_PHOTO_ORDER = {"devanture": 0, "realisation": 1, "equipe": 2}


def client_assets(business_data: dict) -> dict:
    """Contenus fournis par le client (espace client / onboarding), prioritaires sur tout le reste.

    Renvoie {"photos": [...], "videos": [...], "logo": str, "info": {...}} ; listes vides si rien.
    """
    profile = business_data.get("client_profile")
    if not isinstance(profile, dict):
        return {"photos": [], "videos": [], "logo": "", "info": {}}
    media = profile.get("media") or {}

    def url_of(item):
        # URL fournie par le client : http(s) uniquement, sans guillemet ni chevron (anti-XSS).
        url = item.get("url") if isinstance(item, dict) else item
        return safe_http_url(url)

    photos = sorted((p for p in (media.get("photos") or []) if url_of(p)),
                    key=lambda p: _CLIENT_PHOTO_ORDER.get(p.get("kind") if isinstance(p, dict) else "", 3))
    identity, contact = profile.get("identity") or {}, profile.get("contact") or {}
    activity, social = profile.get("activity") or {}, profile.get("social") or {}
    info = {
        "name": identity.get("business_name") or "",
        "phone": contact.get("phone") or "",
        "whatsapp": contact.get("whatsapp") or "",
        "address": contact.get("address") or "",
        "description": activity.get("description") or "",
        "services": [str(x) for x in (activity.get("services") or []) if str(x).strip()],
        "hours": activity.get("hours") if isinstance(activity.get("hours"), list) else [],
        "social": {k: safe_http_url(v) for k, v in social.items() if safe_http_url(v)},
    }
    return {
        "photos": [url_of(p) for p in photos],
        "videos": [u for u in (url_of(v) for v in (media.get("videos") or [])) if u],
        "logo": url_of(identity.get("logo_url") or ""),
        "info": {k: v for k, v in info.items() if v},
    }


def web_collected_prompt(business_data: dict) -> str:
    profile = business_data.get("client_profile")
    web = profile.get("web_collected") if isinstance(profile, dict) else None
    if not isinstance(web, dict):
        return ""
    # Comptes trouvés par recherche : pas encore sûrs que ce soit le bon commerce.
    trusted = web.get("confirmed_by_client") or "linked_from_official_website" in (web.get("social_verified") or {}).values()
    if not trusted:
        return ""
    lines = []
    menu = [m for m in (web.get("menu") or []) if isinstance(m, dict) and m.get("name")]
    if menu:
        lines.append("Carte réelle lue sur les réseaux du commerce (section CARTE / PRODUITS avec ces noms et "
                     "prix exacts, sans en inventer) : "
                     + " · ".join(f"{m['name']}{' — ' + m['price'] if m.get('price') else ''}" for m in menu[:30]))
    info = web.get("info") or {}
    if isinstance(info.get("description"), str) and info["description"].strip():
        lines.append(f"Présentation publiée par le commerce (s'en inspirer) : {info['description'].strip()[:600]}")
    if info.get("hours"):
        lines.append(f"Horaires publiés sur leurs réseaux : {str(info['hours'])[:300]}")
    social = {k: v for k, v in (web.get("social") or {}).items()
              if web.get("confirmed_by_client") or (web.get("social_verified") or {}).get(k) == "linked_from_official_website"}
    if social:
        lines.append("Réseaux sociaux (icônes cliquables dans le footer) : "
                     + " | ".join(f"{k} {v}" for k, v in social.items()))
    if not lines:
        return ""
    return "════ CONTENUS PUBLICS DU COMMERCE (Facebook / Instagram) ════\n" + "\n".join(lines) + "\n"


def enforce_client_photos(html: str, photos: list[str], logo: str = "") -> tuple[str, int]:
    """Place les photos du client que le modèle n'a pas utilisées, dans l'ordre du document.

    Les premières images du site (hero, présentation…) qui ne viennent pas du client sont
    remplacées, une par photo manquante. Le logo, les icônes et les images data: sont laissés.
    Renvoie (html, nombre de photos placées).
    """
    photos = [p for p in (safe_http_url(x) for x in photos) if p]  # URL client : jamais d'attribut cassable
    if not html or not photos:
        return html, 0
    client = set(photos)
    remaining = [p for p in photos if p not in html]
    if not remaining:
        return html, 0
    body_at = max(html.lower().find("<body"), 0)
    head, body = html[:body_at], html[body_at:]
    placed = 0

    def replaceable(url: str, tag: str = "") -> bool:
        low = (url + " " + tag).lower()
        return (url not in client and url != logo and not url.startswith("data:")
                and ".svg" not in low and "logo" not in low and "icon" not in low)

    def swap(match, url_group: int, rebuild):
        nonlocal placed
        url = match.group(url_group)
        if remaining and replaceable(url, match.group(0)):
            placed += 1
            return rebuild(match, remaining.pop(0))
        return match.group(0)

    # Les images <img> et les fonds CSS sont traités ensemble, dans l'ordre d'apparition.
    pattern = re.compile(
        r'(<img\b[^>]*?\bsrc\s*=\s*)(["\'])([^"\']+)\2'
        r'|(url\(\s*)(["\']?)(https?://[^"\')\s]+)\5(\s*\))', re.I)

    def repl(m):
        if m.group(3):  # <img src="…">
            return swap(m, 3, lambda mm, new: f"{mm.group(1)}{mm.group(2)}{new}{mm.group(2)}")
        return swap(m, 6, lambda mm, new: f"{mm.group(4)}{mm.group(5)}{new}{mm.group(5)}{mm.group(7)}")

    body = pattern.sub(repl, body)
    return head + body, placed


def enforce_client_logo(html: str, logo: str, name: str = "") -> str:
    """Ajoute le logo du client au début de la barre de navigation si le modèle l'a oublié."""
    logo = safe_http_url(logo)
    if not html or not logo or logo in html:
        return html
    m = re.search(r"<nav\b[^>]*>", html, re.I)
    if not m:
        return html
    alt = _html.escape(name or "Logo", quote=True)
    tag = (f'<img src="{_html.escape(logo, quote=True)}" alt="{alt}" data-client-logo '
           'style="height:40px;width:auto;max-width:160px;object-fit:contain;margin-right:12px;vertical-align:middle">')
    return html[:m.end()] + tag + html[m.end():]


def is_sales_email_valid(text: str, demo_url: str = "", owner_first_name: str = "") -> list:
    """Return the list of problems in a prospection email (empty list means valid)."""
    body_text = (text or "").strip()
    if not body_text:
        return ["email vide"]

    problems = []
    if SALES_EMAIL_SIGNATURE not in body_text:
        problems.append("signature absente ou incorrecte")
    if re.search(r"Cordialement", body_text, re.I):
        problems.append("formule 'Cordialement' interdite")
    if re.search(r"[\[\]{}]", body_text) or _SALES_EMAIL_PLACEHOLDER_RE.search(body_text):
        problems.append("placeholder restant")
    if _SALES_EMAIL_ARTIFACT_RE.search(body_text):
        problems.append("artefact technique ou Markdown")

    first_line = next((ln.strip() for ln in body_text.split("\n") if ln.strip()), "")
    if not re.match(r"^Bonjour\b.*,$", first_line):
        problems.append("salutation absente")
    elif owner_first_name and owner_first_name.strip().lower() not in first_line.lower():
        problems.append("prénom du gérant absent de la salutation")

    word_count = len(body_text.split())
    if not SALES_EMAIL_MIN_WORDS <= word_count <= SALES_EMAIL_MAX_WORDS:
        problems.append(f"longueur hors plage ({word_count} mots)")

    if demo_url and demo_url not in body_text:
        problems.append("lien de démo absent")

    # The last sentence must be closed; the demo link and its "...:" intro line are not sentences.
    sentence_lines = [
        ln.strip() for ln in _strip_sales_signoff(body_text).split("\n")
        if ln.strip() and not ln.strip().endswith(":") and not re.match(r"^https?://\S+$", ln.strip())
    ]
    if sentence_lines and not re.search(r"[.!?…\"')»]$", sentence_lines[-1]):
        problems.append("fin de texte tronquée")

    if _SALES_EMAIL_PRICE_RE.search(_strip_sales_signoff(body_text)):
        problems.append("prix présent dans le corps")

    return problems


class LocalPulseManager:
    def __init__(self, business_data: dict, log_queue=None):
        self.business_data = business_data
        self.log_queue     = log_queue
        self.log_buffer    = None   # attached by orchestration task for polling
        self.business_id   = business_data.get("business_id")
        self._disabled_providers = set()

        # Lazy-init providers only if keys are present
        self._gemini_ready = False
        gemini_key = os.environ.get("GEMINI_API_KEY", "")
        if gemini_key:
            try:
                import google.generativeai as genai
                genai.configure(api_key=gemini_key)
                self._genai = genai
                self._gemini_ready = True
            except Exception:
                self._genai = None
        else:
            self._genai = None

        self.openai_client = None
        openai_key = os.environ.get("OPENAI_API_KEY", "")
        if openai_key:
            try:
                from openai import OpenAI
                self.openai_client = OpenAI(api_key=openai_key)
            except Exception:
                self.openai_client = None

        self.mistral_client = None
        mistral_key = os.environ.get("MISTRAL_API_KEY", "")
        if mistral_key:
            try:
                from mistralai import Mistral
                self.mistral_client = Mistral(api_key=mistral_key)
            except Exception:
                pass

        import asyncio
        try:
            self.loop = asyncio.get_running_loop()
        except Exception:
            self.loop = None

        try:
            import redis
            self.redis_client = redis.Redis(host='localhost', port=6379, db=0, decode_responses=True)
            self.redis_client.ping()
        except Exception:
            self.redis_client = None

        self.sector         = self._detect_sector(business_data.get("types", []))
        self.sector_profile = SECTOR_PROFILES[self.sector]
        # Design V2 is intentionally finer than the legacy photo/content sector:
        # bakery != cafe, hair != beauty, dentist != medical, etc.
        self.site_design = resolve_site_design(
            business_data.get("types", []),
            business_data.get("name", ""),
            business_data.get("business_id", ""),
        )
        self.design_brief   = None

    # ──────────────────────────────────────────────────────────────
    #  HELPERS
    # ──────────────────────────────────────────────────────────────

    def _detect_sector(self, types: list) -> str:
        # Google Places types are not ordered by commercial relevance. A generic
        # "store" can precede a precise "ice_cream_shop" or "florist" type.
        specific = {
            "ice_cream_shop": "cafe", "dessert_shop": "cafe",
            "juice_shop": "cafe", "coffee_shop": "cafe",
            "florist": "retail", "bakery": "cafe",
        }
        for t in types or []:
            if t in specific:
                return specific[t]
        for t in types or []:
            if t in SECTOR_TYPE_MAP and t not in {"store", "establishment", "point_of_interest"}:
                return SECTOR_TYPE_MAP[t]
        return "retail" if "store" in (types or []) else "generic"

    def _push_log(self, agent: str, message: str, msg_type: str = "chat"):
        entry = {"agent": agent, "message": message, "type": msg_type}
        if self.log_queue and self.loop:
            self.loop.call_soon_threadsafe(self.log_queue.put_nowait, entry)
        if msg_type != "stream_token" and self.log_buffer is not None:
            self.log_buffer.append(entry)
        if self.redis_client and self.business_id:
            try:
                self.redis_client.rpush(f"logs:{self.business_id}", json.dumps(entry))
                self.redis_client.expire(f"logs:{self.business_id}", 3600)
            except Exception:
                pass

    def _build_dynamic_fal_prompts(self, needed: int) -> list:
        """Demande au LLM des prompts Flux SUR MESURE pour ce commerce précis,
        en s'appuyant sur son nom + ses avis Google réels — plutôt que des
        prompts génériques par secteur qui ratent les concepts spécifiques
        (ex: hébergement en bulle transparente, thème particulier, etc.).
        Fallback silencieux sur SECTOR_FAL_PROMPTS si l'appel échoue."""
        biz = self.business_data
        reviews = [r.get("text", "") for r in (biz.get("reviews") or []) if r.get("text")]
        review_snippets = " | ".join(r[:150] for r in reviews[:5]) or "aucun avis disponible"

        prompt = f"""Tu es directeur artistique spécialisé en photographie commerciale pour sites web professionnels en Martinique et Guadeloupe (Caraïbes françaises).
Tu prépares des prompts pour Flux Dev (génération d'images photoréalistes) pour le site web de CE commerce précis :

Nom : {biz.get('name')}
Secteur détecté : {self.site_design['label']}
Extraits d'avis clients Google (utilise-les pour identifier le CONCEPT RÉEL, la spécialité, l'ambiance, les produits phares) : {review_snippets}

RÈGLES STRICTES pour chaque prompt :
1. Commence TOUJOURS par "Professional commercial photography of"
2. Décris précisément CE QU'ON VOIT : les produits/services spécifiques à ce commerce (pas génériques)
3. CONTEXTE CARIBÉEN OBLIGATOIRE : intègre des marqueurs visuels Caraïbes françaises — végétation tropicale visible, bois créole, couleurs vives antillaises, lumière caraïbe intense, architecture locale
4. DIVERSITÉ ETHNIQUE ANTILLAISE : quand des personnes sont pertinentes (section équipe, accueil client), décris explicitement "Afro-Caribbean French professionals" ou "mixed-heritage Caribbean people" — jamais de personnages européens génériques
5. Précise l'ambiance lumineuse : "warm Caribbean sunlight" / "golden tropical hour" / "soft diffused tropical daylight"
6. Ajoute des détails photo : "shallow depth of field" / "sharp focus" / "bokeh background"
7. Termine CHAQUE prompt par : "photorealistic, 8k, professional DSLR, Martinique Caribbean atmosphere, no text"
8. Varie les sujets sur les {needed} prompts : 1 photo extérieure/devanture locale, 1-2 photos produits ou services en gros plan, 1 photo intérieure ambiance
9. Les photos de produits/intérieurs sans personnes : termine par "no people, no text"
10. JAMAIS de style illustratif, cartoon ou artistique — UNIQUEMENT photoréaliste

Génère exactement {needed} prompts en ANGLAIS, adaptés à CE commerce précis en contexte antillais.

Réponds UNIQUEMENT avec un tableau JSON de {needed} strings, sans markdown, sans explication. Exemple : ["Professional commercial photography of...", "Professional commercial photography of..."]"""

        try:
            raw = self._call(prompt, max_tokens=900)
            clean = raw.replace("```json", "").replace("```", "").strip()
            generated = json.loads(clean)
            if isinstance(generated, list) and generated and all(isinstance(p, str) and p.strip() for p in generated):
                self._push_log("Visions Artist", "✨ Prompts photo personnalisés générés pour ce commerce.", "chat")
                return generated[:needed]
        except Exception as e:
            self._push_log("Visions Artist", f"⚠️ Prompts sur mesure indisponibles, secteur générique utilisé : {e}", "system")

        return SECTOR_FAL_PROMPTS.get(self.sector, SECTOR_FAL_PROMPTS["generic"])[:needed]

    def _generate_images_fal(self, needed: int = 4) -> list:
        """Generate photos with fal.ai Flux Dev/Schnell. Returns list of image URLs.
        Sets self._fal_balance_error = True when the account has insufficient credits."""
        self._fal_balance_error = False
        fal_key = os.environ.get("FAL_KEY", "")
        if not fal_key:
            return []
        try:
            import fal_client
        except ImportError:
            return []

        os.environ["FAL_KEY"] = fal_key
        prompts = self._build_dynamic_fal_prompts(needed)
        urls = []

        BALANCE_KEYWORDS = ("insufficient", "balance", "credit", "402", "payment", "quota exceeded", "billing")

        for i, prompt_text in enumerate(prompts[:needed]):
            try:
                self._push_log("Visions Artist",
                    f"🎨 Génération photo {i+1}/{min(needed, len(prompts))} avec Flux AI...", "chat")
                for model_id, steps in [("fal-ai/flux/dev", 28), ("fal-ai/flux/schnell", 8)]:
                    try:
                        handler = fal_client.submit(
                            model_id,
                            arguments={
                                "prompt": prompt_text,
                                "image_size": "landscape_4_3",
                                "num_inference_steps": steps,
                                "guidance_scale": 3.5,
                                "enable_safety_checker": True,
                                "num_images": 1,
                            }
                        )
                        result = handler.get()
                        if result.get("images"):
                            url = result["images"][0]["url"]
                            urls.append(url)
                            self._push_log("Visions Artist", f"✅ Photo {i+1} prête ({model_id.split('/')[-1]})", "chat")
                            break
                    except Exception as model_err:
                        err_str = str(model_err).lower()
                        if any(k in err_str for k in BALANCE_KEYWORDS):
                            self._fal_balance_error = True
                            self._push_log("Visions Artist", "⚠️ Solde FAL insuffisant — fallback Pexels activé.", "system")
                            return urls  # stop immediately, caller will use Pexels
                        if "schnell" in model_id:
                            raise model_err
                        self._push_log("Visions Artist", f"⚠️ {model_id} indisponible, fallback schnell...", "system")
                        continue
            except Exception as e:
                err_str = str(e).lower()
                if any(k in err_str for k in BALANCE_KEYWORDS):
                    self._fal_balance_error = True
                    self._push_log("Visions Artist", "⚠️ Solde FAL insuffisant — fallback Pexels activé.", "system")
                    return urls
                self._push_log("Visions Artist", f"⚠️ Photo {i+1} ignorée : {e}", "chat")

        return urls

    def _build_image_search_keywords(self, needed: int) -> list:
        """Demande au LLM de courtes requêtes de recherche (3-6 mots, EN)
        décrivant les photos qui illustreraient fidèlement CE commerce —
        utilisé pour chercher sur Pexels quand Fal n'est pas dispo/échoue.
        Couvre les niches absentes des secteurs codés en dur (poissonnerie,
        hébergement insolite, etc.) car basé sur le commerce réel, pas un secteur figé."""
        biz = self.business_data
        reviews = [r.get("text", "") for r in (biz.get("reviews") or []) if r.get("text")]
        review_snippets = " | ".join(r[:150] for r in reviews[:5]) or "aucun avis disponible"

        prompt = f"""Commerce : {biz.get('name')}
Secteur détecté : {self.sector_profile['label']}
Extraits d'avis clients : {review_snippets}

Génère exactement {needed} requêtes de recherche d'images en ANGLAIS (3-5 mots chacune) pour trouver des photos professionnelles sur Pexels représentant CE commerce en contexte caribéen.

RÈGLES :
- Termes visuels concrets et spécifiques : "grilled fresh fish Caribbean plate" pas "local restaurant food"
- Intègre des marqueurs caribéens quand pertinent : "tropical", "Caribbean", "Antilles"
- Varie les angles : produit gros plan, intérieur ambiance, devanture extérieure
- Jamais de termes génériques comme "small business" ou "local shop"

Réponds UNIQUEMENT avec un tableau JSON de {needed} strings, sans markdown, sans explication."""

        try:
            raw = self._call(prompt, max_tokens=400)
            clean = raw.replace("```json", "").replace("```", "").strip()
            keywords = json.loads(clean)
            if isinstance(keywords, list) and keywords and all(isinstance(k, str) and k.strip() for k in keywords):
                return keywords[:needed]
        except Exception as e:
            self._push_log("Visions Artist", f"⚠️ Mots-clés Pexels indisponibles : {e}", "system")

        # Filet ultime si le LLM échoue aussi : secteur + nom du commerce
        return [f"{self.sector_profile['label']} {biz.get('name', '')}"] * needed

    def _search_pexels_images(self, query: str) -> str:
        pexels_key = os.environ.get("PEXELS_API_KEY", "")
        if not pexels_key:
            return None

        def _fetch(q: str):
            try:
                import requests
                resp = requests.get(
                    "https://api.pexels.com/v1/search",
                    headers={"Authorization": pexels_key},
                    params={"query": q, "per_page": 5, "orientation": "landscape", "size": "large"},
                    timeout=8,
                )
                resp.raise_for_status()
                photos = resp.json().get("photos", [])
                if photos:
                    best = max(photos, key=lambda p: p.get("liked", 0) or 0)
                    return best["src"].get("large2x") or best["src"]["large"]
            except Exception:
                pass
            return None

        url = _fetch(query)
        if url:
            return url

        short_query = " ".join(query.split()[:2])
        if short_query != query:
            url = _fetch(short_query)
            if url:
                self._push_log("Visions Artist", f"ℹ️ Pexels fallback query : « {short_query} »", "system")
                return url

        return None

    def _generate_images_pexels(self, needed: int = 4) -> list:
        """Fallback gratuit si Fal est absent/échoue : recherche d'images
        libres de droits sur Pexels via des mots-clés générés pour CE commerce."""
        if not os.environ.get("PEXELS_API_KEY"):
            return []
        keywords = self._build_image_search_keywords(needed)
        urls = []
        for i, kw in enumerate(keywords[:needed]):
            self._push_log("Visions Artist", f"🔎 Recherche Pexels {i+1}/{len(keywords[:needed])} : « {kw} »...", "chat")
            url = self._search_pexels_images(kw)
            if url:
                urls.append(url)
                self._push_log("Visions Artist", f"✅ Photo {i+1} trouvée", "chat")
            else:
                self._push_log("Visions Artist", f"⚠️ Aucun résultat Pexels pour « {kw} »", "chat")
        return urls

    def _provider_error_kind(self, exc: Exception) -> str | None:
        """Classify provider failures that should fall through to the next model."""
        msg = str(exc).lower()
        if any(k in msg for k in [
            "429", "quota", "resource_exhausted", "rate_limit", "retry_delay",
            "limit exceeded", "too many", "prepayment",
        ]):
            return "quota"
        if any(k in msg for k in [
            "404", "not found", "no longer available", "deprecated",
            "model not available", "unsupported model",
        ]):
            return "unavailable"
        return None

    def _call(self, prompt: str, max_tokens: int = 2048, system: str = "", temperature: float = 0.2) -> str:
        """Call with provider fallback chain and per-run dead-provider cache."""
        temperature = max(0.0, min(1.0, float(temperature)))
        last_error = None

        for provider in PROVIDERS_TEXT:
            name = provider["name"]
            if name in self._disabled_providers:
                continue

            try:
                return self._call_provider(provider, prompt, max_tokens, system, temperature)
            except Exception as e:
                kind = self._provider_error_kind(e)
                if kind:
                    self._disabled_providers.add(name)
                    label = "quota atteint" if kind == "quota" else "modèle indisponible"
                    self._push_log("Système", f"⏭️ {name} {label} → provider suivant...", "system")
                    last_error = e
                    continue
                raise

        raise last_error or RuntimeError("Tous les providers ont échoué")

    def _call_provider(self, provider: dict, prompt: str, max_tokens: int, system: str, temperature: float = 0.2) -> str:
        """Single provider call — raises on any error."""
        if provider["type"] == "gemini":
            if not self._genai:
                raise Exception("429 no key")
            model = self._genai.GenerativeModel(
                provider["model"],
                system_instruction=system if system else None
            )
            resp = model.generate_content(
                prompt,
                generation_config=self._genai.GenerationConfig(max_output_tokens=max_tokens, temperature=temperature)
            )
            return resp.text

        elif provider["type"] == "openai":
            if not self.openai_client:
                raise Exception("429 no OpenAI key")
            response = self.openai_client.responses.create(
                model=provider["model"],
                instructions=system if system else None,
                input=prompt,
                max_output_tokens=max_tokens,
            )
            text = getattr(response, "output_text", None)
            if not text:
                raise RuntimeError("OpenAI response contained no output_text")
            return text

        elif provider["type"] == "mistral":
            if not self.mistral_client:
                raise Exception("429 no key")
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            resp = self.mistral_client.chat.complete(
                model=provider["model"],
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            return resp.choices[0].message.content

    def _stream_provider(self, provider: dict, prompt: str, system: str):
        """Returns a generator of text chunks for streaming HTML generation."""
        if provider["type"] == "gemini":
            if not self._genai:
                raise Exception("429 no key")
            model = self._genai.GenerativeModel(
                provider["model"],
                system_instruction=system if system else None
            )
            response = model.generate_content(
                prompt,
                generation_config=self._genai.GenerationConfig(max_output_tokens=65536),
                stream=True
            )
            for chunk in response:
                try:
                    yield chunk.text or ""
                except Exception:
                    yield ""

        elif provider["type"] == "openai":
            if not self.openai_client:
                raise Exception("429 no OpenAI key")
            # Responses API fallback. We yield the complete response as one
            # chunk so the surrounding HTML pipeline remains provider-agnostic.
            response = self.openai_client.responses.create(
                model=provider["model"],
                instructions=system if system else None,
                input=prompt,
                max_output_tokens=65536,
            )
            text = getattr(response, "output_text", None)
            if not text:
                raise RuntimeError("OpenAI response contained no output_text")
            yield text

        elif provider["type"] == "mistral":
            if not self.mistral_client:
                raise Exception("429 no key")
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            with self.mistral_client.chat.stream(
                model=provider["model"],
                messages=messages,
                max_tokens=16384,
            ) as stream:
                for event in stream:
                    delta = event.data.choices[0].delta.content
                    yield delta or ""

    # ──────────────────────────────────────────────────────────────
    #  PHASE 0 — DESIGN BRIEF
    # ──────────────────────────────────────────────────────────────

    def _parse_design_json(self, raw: str) -> dict:
        """Parse and minimally validate a design brief JSON response."""
        text = (raw or "").strip()
        text = re.sub(r'^\`\`\`(?:json)?\s*', '', text, flags=re.I)
        text = re.sub(r'\s*\`\`\`$', '', text)
        decoder = json.JSONDecoder()
        last_error = None
        for idx, ch in enumerate(text):
            if ch != "{":
                continue
            candidate = _sanitize_json_strings(text[idx:])
            candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
            try:
                obj, _ = decoder.raw_decode(candidate)
                if not isinstance(obj, dict):
                    continue
                required = ("template", "colors", "fonts", "mood", "sections_order")
                missing = [key for key in required if key not in obj]
                if missing:
                    raise ValueError("Champs design manquants : " + ", ".join(missing))
                if not isinstance(obj.get("colors"), dict):
                    raise ValueError("colors doit être un objet JSON")
                if not isinstance(obj.get("fonts"), dict):
                    raise ValueError("fonts doit être un objet JSON")
                if not isinstance(obj.get("sections_order"), list):
                    raise ValueError("sections_order doit être une liste")
                return obj
            except Exception as exc:
                last_error = exc
        raise last_error or ValueError("Aucun objet JSON design valide trouvé")

    def _repair_design_json(self, raw: str, parse_error: Exception) -> dict:
        """One repair attempt before the deterministic fallback."""
        repair_prompt = f"""Tu es un réparateur JSON strict.
La réponse suivante devait être un objet JSON de brief design mais elle est invalide.

ERREUR :
{str(parse_error)}

RÉPONSE INVALIDE :
{(raw or '')[:12000]}

Corrige uniquement la syntaxe JSON et les types nécessaires.
N'ajoute aucun fait.
Ne change pas le sens du brief.
Retourne uniquement UN objet JSON valide, sans markdown ni explication.
Conserve les clés : template, sector, colors, fonts, mood, unique_angle, sections_order, animations, css_variables.
"""
        repaired = self._call(repair_prompt, max_tokens=2200, temperature=0.1)
        return self._parse_design_json(repaired)

    def run_design_crew(self) -> dict:
        """Phase 0 : Gemini call for design brief."""
        biz     = self.business_data
        profile = self.sector_profile

        self._push_log("Le Designer",
            f"🎨 Analyse du secteur **{profile['label']}** pour **{biz.get('name')}**...", "chat")

        prompt = f"""Tu es un Lead Designer expert en sites web PME françaises.

Crée le brief design complet pour **{biz.get('name')}** ({biz.get('address', '')}).
Secteur historique : {profile['label']}
Catégorie design fine : {self.site_design['label']}
Style de base : {profile['hint']}
Note Google : {biz.get('rating', 'N/A')}/5
Sections métier : {' > '.join(profile['sections'])}

{build_design_prompt_directive(self.site_design)}

Réponds UNIQUEMENT avec un JSON valide (aucun texte avant ou après) :
{{
  "template": "nom-du-concept-design",
  "sector": "{self.sector}",
  "colors": {{
    "primary": "#hex", "secondary": "#hex", "accent": "#hex",
    "background": "#hex", "surface": "#hex", "text": "#hex", "text_muted": "#hex"
  }},
  "fonts": {{"heading": "Nom Google Font", "body": "Nom Google Font"}},
  "hero": {{"style": "fullscreen-dark", "overlay_opacity": 0.6, "text_align": "center"}},
  "cards": {{"style": "glass", "border_radius": "rounded-xl"}},
  "buttons": {{"primary_style": "filled", "border_radius": "rounded-full"}},
  "mood": "3-5 adjectifs décrivant l'ambiance",
  "unique_angle": "Proposition de valeur unique pour ce commerce",
  "sections_order": {json.dumps(profile['sections'])},
  "animations": "elegant",
  "css_variables": {{
    "--color-primary": "#hex", "--color-secondary": "#hex", "--color-accent": "#hex",
    "--color-bg": "#hex", "--color-surface": "#hex", "--color-text": "#hex",
    "--font-heading": "'Nom', serif", "--font-body": "'Nom', sans-serif",
    "--radius-card": "1rem", "--radius-btn": "9999px"
  }}
}}"""

        try:
            raw = self._call(prompt, max_tokens=2200, temperature=0.2)
            try:
                self.design_brief = self._parse_design_json(raw)
            except Exception as parse_error:
                self._push_log(
                    "Le Designer",
                    f"🛠️ JSON design invalide — réparation automatique : {parse_error}",
                    "system",
                )
                self.design_brief = self._repair_design_json(raw, parse_error)
                self._push_log("Le Designer", "✅ JSON du brief design réparé automatiquement.", "chat")
        except Exception as e:
            self._push_log("Le Designer", f"⚠️ Brief simplifié (fallback après réparation) : {e}", "chat")
            self.design_brief = {
                "template": "universal-modern", "sector": self.sector,
                "colors": {
                    "primary": "#0071E3", "secondary": "#1A1A2E", "accent": "#0071E3",
                    "background": "#FFFFFF", "surface": "#F8FAFC",
                    "text": "#1A1A1A", "text_muted": "#64748B"
                },
                "fonts": {"heading": "Playfair Display", "body": "Inter"},
                "hero": {"style": "editorial", "overlay_opacity": 0.35, "text_align": "left"},
                "cards": {"style": "soft", "border_radius": "rounded-xl"},
                "buttons": {"primary_style": "filled", "border_radius": "rounded-full"},
                "mood": "moderne, professionnel",
                "unique_angle": biz.get("name", ""),
                "sections_order": profile["sections"],
                "animations": "elegant",
                "css_variables": {
                    "--color-primary": "#0071E3", "--color-secondary": "#1A1A2E",
                    "--color-accent": "#0071E3", "--color-bg": "#FFFFFF",
                    "--color-surface": "#F8FAFC", "--color-text": "#1A1A1A",
                    "--font-heading": "'Playfair Display', serif",
                    "--font-body": "'Inter', sans-serif",
                    "--radius-card": "1rem", "--radius-btn": "9999px"
                },
            }

        self._push_log("Le Designer",
            f"✅ Concept : **{self.design_brief.get('template', 'moderne')}** — {self.design_brief.get('mood', '')}",
            "chat")
        return self.design_brief

    # ──────────────────────────────────────────────────────────────
    #  PHASE 1 — INVESTIGATION + COPYWRITING
    # ──────────────────────────────────────────────────────────────

    def run_prep_crew(self) -> dict:
        """Phase 1 : Gemini calls for investigation + copywriting."""
        biz     = self.business_data
        profile = self.sector_profile
        design_summary = f"Concept : {self.design_brief.get('template')} | Mood : {self.design_brief.get('mood')}" \
                         if self.design_brief else ""

        # ── Investigation ──
        self._push_log("L'Éclaireur",
            f"🔍 Investigation de **{biz.get('name')}** ({biz.get('address', '')})...", "chat")

        invest_prompt = f"""Tu es un consultant senior spécialisé dans la transformation digitale des PME françaises.
Tu analyses ce commerce pour préparer un commercial à une prise de contact. Le rapport doit être exhaustif et actionnable.

════ DONNÉES DU COMMERCE ════
Nom : {biz.get('name')}
Adresse : {biz.get('address', '')}
Secteur : {profile['label']}
Note Google : {biz.get('rating', 'N/A')}/5 ({biz.get('user_ratings_total', 0)} avis)
Téléphone : {biz.get('phone', 'non communiqué')}
Site web connu : {biz.get('website', 'non renseigné')}

Rédige un rapport complet structuré en 7 sections :

## 1. 📊 FICHE IDENTITÉ
Présentation du commerce, type d'établissement, clientèle cible probable et positionnement marché. Ne donne une ancienneté ou une taille que si elle est sourcée dans les données.

## 2. 🔍 DIAGNOSTIC DIGITAL ACTUEL
Analyse détaillée de la présence en ligne :
- Site web : existence, qualité supposée, responsive/mobile, SEO visible
- Fiche Google My Business : complétude, photos, réponses aux avis
- Réseaux sociaux : présence estimée (Facebook, Instagram, TikTok)
- Note et avis : analyse qualitative des {biz.get('user_ratings_total', 0)} avis (points récurrents positifs/négatifs)
- Visibilité locale vs concurrents
Score Digital Gap : X/10 (10 = totalement absent du digital)

## 3. ⚡ OPPORTUNITÉS IDENTIFIÉES
Liste des 5 opportunités prioritaires avec impact estimé (CA, clients, visibilité) :
1. [Opportunité] → Impact estimé : ...
2. ...

## 4. 💡 RECOMMANDATIONS SERVICES
Solutions concrètes à proposer au propriétaire, par ordre de priorité :
1. Site vitrine professionnel → Pourquoi c'est urgent, ROI attendu
2. Référencement local SEO → Mots-clés cibles, visibilité estimée
3. Gestion avis Google → Impact sur le chiffre d'affaires
4. Présence réseaux sociaux → Quel réseau, quelle fréquence
5. [Autres selon le secteur]

## 5. 🎯 SCRIPT COMMERCIAL (pour le commercial)
Arguments clés pour convaincre le propriétaire :
- Accroche d'entrée (phrase d'ouverture percutante)
- 3 douleurs à mentionner (ce qu'il perd sans présence digitale)
- 3 bénéfices concrets à projeter (chiffres, exemples secteur)
- Réponses aux 3 objections classiques (prix, temps, "je n'en ai pas besoin")
- Proposition de valeur finale (closing)

## 6. 📈 PROJECTION ROI 12 MOIS
Estimation de l'impact d'une transformation digitale complète :
- Nouveaux clients mensuels estimés : +X
- Augmentation CA estimée : +X%
- Valeur client annuelle : X€
- ROI investissement digital : Xx en 12 mois"""

        try:
            report = self._call(invest_prompt, max_tokens=4000)
            self._push_log("L'Éclaireur", "✅ Rapport d'investigation terminé.", "chat")
        except Exception as e:
            report = f"Analyse de {biz.get('name')} — Commerce local secteur {profile['label']}."
            self._push_log("L'Éclaireur", f"⚠️ Analyse simplifiée : {e}", "chat")

        # ── Copywriting ──
        self._push_log("Le Stratège",
            f"✍️ Rédaction du copywriting pour **{biz.get('name')}**...", "chat")

        copy_prompt = f"""Tu es un copywriter senior spécialisé en PME françaises et conversion web.

════ CONTEXTE ════
Commerce : {biz.get('name')} | Secteur : {profile['label']}
Adresse : {biz.get('address', '')} | Note : {biz.get('rating', 'N/A')}/5
{f"Brief design : {design_summary}" if design_summary else ""}

Rapport d'analyse :
{report[:2000]}

════ PRODUCTION COPYWRITING COMPLÈTE ════

## ACCROCHE & SLOGAN
- Slogan principal (5-8 mots, mémorable, français)
- Sous-titre hero (15-20 mots, bénéfice client immédiat)
- Tagline secondaire (variante pour A/B test)

## SECTION HERO
Texte principal du hero (2-3 phrases percutantes, orientées bénéfice client, en français)

## À PROPOS
2 paragraphes (120 mots chacun) :
- Paragraphe 1 : histoire, fondateur, ancrage local, passion du métier
- Paragraphe 2 : valeurs, engagement qualité, clientèle fidèle, différence

## SERVICES / PRODUITS PHARES
{profile['special_instructions']}
Pour chaque service/produit : Nom accrocheur | Description 30 mots | Prix estimé | Bénéfice client

## ARGUMENTS DIFFÉRENCIANTS
3 arguments forts vs la concurrence (format : Titre court + explication 20 mots)

## PREUVES SOCIALES
Utilise uniquement les avis clients réels fournis dans les données.
S'il n'y a aucun avis vérifié, n'invente aucun témoignage.

## APPELS À L'ACTION
- CTA principal : "{profile['cta_primary']}" (contexte d'utilisation)
- CTA secondaire : "{profile['cta_secondary']}" (contexte)
- CTA urgence : offre limitée ou promotion type

## SEO LOCAL
5 mots-clés prioritaires pour le référencement local de {biz.get('name')}"""

        try:
            copywriting = self._call(copy_prompt, max_tokens=3500)
            self._push_log("Le Stratège", "✅ Copywriting terminé.", "chat")
        except Exception as e:
            copywriting = f"Bienvenue chez {biz.get('name')} — votre expert {profile['label']} local."
            self._push_log("Le Stratège", f"⚠️ Copy simplifié : {e}", "chat")

        return {
            "report": report,
            "copywriting": copywriting,
            "ai_photos": "",
            "design": json.dumps(self.design_brief) if self.design_brief else "",
        }

    # ──────────────────────────────────────────────────────────────
    #  HTML GENERATION (streaming)
    # ──────────────────────────────────────────────────────────────

    def _generate_html_streaming(self, prep_data: dict, all_photos: list = None) -> str:
        biz     = self.business_data
        profile = self.sector_profile
        design  = self.design_brief or {}

        # Les coordonnées saisies par le client (espace client) remplacent celles de la fiche Google.
        client_info = client_assets(biz)["info"]
        name    = client_info.get("name") or biz.get("name") or "Mon Commerce"
        address = client_info.get("address") or biz.get("address") or ""
        phone   = client_info.get("phone") or biz.get("phone") or ""
        rating  = biz.get("rating") or 0

        whatsapp = re.sub(r'[\s\-\.]', '', client_info.get("whatsapp") or phone)
        if whatsapp.startswith("0"):
            whatsapp = "+33" + whatsapp[1:]

        encoded_address = urllib.parse.quote(address)
        report      = prep_data.get("report", "")[:3000]
        copywriting = prep_data.get("copywriting", "")[:2000]

        # Proxy Google Places photo URLs through backend to avoid CORS / API-key referrer issues
        def _proxify(url: str) -> str:
            if url.startswith("/photo"):
                return url
            if "places.googleapis.com" in url or "maps.googleapis.com" in url:
                return f"/photo?url={urllib.parse.quote(url, safe='')}"
            return url

        if all_photos is None:
            # Appelé sans liste pré-calculée (ex: appel direct hors run_build_crew)
            # → on construit ici, en dernier recours. Sinon on réutilise celle
            # déjà générée par run_build_crew pour éviter un 2e appel Fal payant.
            biz_photos2 = [p for p in (self.business_data.get("photos") or [])
                           if isinstance(p, str) and p.startswith("http")]
            review_photos2 = [
                photo.get("url", "") for review in (self.business_data.get("reviews") or [])
                for photo in (review.get("photos") or [])
                if photo.get("url", "").startswith("http")
            ]
            fallbacks  = SECTOR_UNSPLASH.get(self.sector, SECTOR_UNSPLASH["generic"])
            priority_photos2 = client_assets(self.business_data)["photos"] + biz_photos2 + review_photos2
            fal_photos2 = []
            if len(priority_photos2) < 3 and os.environ.get("FAL_KEY"):
                needed = max(0, 6 - len(priority_photos2))
                self._push_log("Visions Artist",
                    f"📸 {len(priority_photos2)} photos disponibles — génération de {needed} images Flux AI...", "chat")
                fal_photos2 = self._generate_images_fal(needed)
            pexels_photos2 = []
            _fal_err2 = getattr(self, '_fal_balance_error', False)
            if (_fal_err2 or len(priority_photos2) + len(fal_photos2) < 3) and os.environ.get("PEXELS_API_KEY"):
                needed2 = max(0, 6 - len(priority_photos2) - len(fal_photos2))
                pexels_photos2 = self._generate_images_pexels(needed2)
            _seen2: set = set()
            _unique2: list = []
            for _p in (priority_photos2 + fal_photos2 + pexels_photos2):
                if _p not in _seen2:
                    _seen2.add(_p)
                    _unique2.append(_p)
            for _p in fallbacks:
                if len(_unique2) >= 10:
                    break
                if _p not in _seen2:
                    _seen2.add(_p)
                    _unique2.append(_p)
            all_photos = _unique2[:10]

        all_photos     = [_proxify(p) for p in all_photos]
        hero_photo     = all_photos[0]
        gallery_photos = all_photos[:8]

        colors      = design.get("colors", {})
        fonts       = design.get("fonts", {})
        css_vars    = design.get("css_variables", {})
        hero_cfg    = design.get("hero", {})
        cta_primary = profile.get("cta_primary", "Nous contacter")
        cta_secondary = profile.get("cta_secondary", "En savoir plus")
        mood        = design.get("mood", "moderne et professionnel")
        template_name = design.get("template", "universal-modern")
        sections_order = design.get("sections_order", profile["sections"])

        css_vars_block = "\n".join(f"        {k}: {v};" for k, v in css_vars.items())
        client_block = self._client_prompt_block()
        reviews_block = self._reviews_prompt_block()

        prompt = f"""Tu es un développeur web senior expert HTML/CSS/Tailwind. Génère le site web complet et professionnel pour cette PME française.

════ BRIEF DESIGN — "{template_name.upper()}" ════
Secteur : {profile['label']} | Catégorie design : {self.site_design['label']} | Ambiance : {mood}

{build_design_prompt_directive(self.site_design)}
Primary : {colors.get('primary', '#0071E3')} | Secondary : {colors.get('secondary', '#1A1A2E')}
Accent : {colors.get('accent', '#FF6B35')} | Background : {colors.get('background', '#FFFFFF')}
Titres : {fonts.get('heading', 'Playfair Display')} | Corps : {fonts.get('body', 'Inter')}
Hero style : {hero_cfg.get('style', 'fullscreen-dark')}

════ COMMERCE ════
Nom : {name} | Adresse : {address} | Tél : {phone}
Note Google : {rating}/5 | Photo hero : {hero_photo}

{client_block}
{reviews_block}
════ RAPPORT & COPYWRITING ════
{report}

{copywriting}

════ SECTIONS : {' → '.join(sections_order)} ════
{profile['special_instructions']}

════ PHOTOS À UTILISER (URLs exactes — n'en invente AUCUNE autre) ════
{chr(10).join(f"Photo {i+1} : {url}" for i, url in enumerate(gallery_photos))}

Règle absolue : chaque <img> doit avoir src= pointant vers une de ces URLs ET un attribut alt descriptif en français. JAMAIS de src inventé, JAMAIS de chemin local, JAMAIS de placeholder.com. Si tu as besoin de plus de photos, réutilise celles de la liste ci-dessus.

════ EXIGENCES TECHNIQUES ════
HEAD :
- <script src="https://cdn.tailwindcss.com"></script>
- Google Fonts pour {fonts.get('heading', 'Playfair Display')} et {fonts.get('body', 'Inter')}
- AOS : CDN + AOS.init({{duration:800, once:true}})
- CSS :root avec variables :
  :root {{ {css_vars_block or f'--color-primary: {colors.get("primary","#0071E3")};'} }}

NAV : position:fixed; top:0; left:0; right:0; z-index:9999; transition:background 0.3s ease;
Ajouter ce JavaScript en fin de <body> pour le scroll (OBLIGATOIRE) :
<script>
const nav = document.querySelector('nav');
window.addEventListener('scroll', () => {{
  if (window.scrollY > 60) {{
    nav.style.background = 'rgba(10,10,20,0.97)';
    nav.style.backdropFilter = 'blur(20px)';
    nav.style.boxShadow = '0 2px 30px rgba(0,0,0,0.5)';
  }} else {{
    nav.style.background = 'rgba(10,10,20,0.15)';
    nav.style.backdropFilter = 'blur(10px)';
    nav.style.boxShadow = 'none';
  }}
}});
</script>
Logo texte + liens smooth-scroll vers les sections + bouton CTA "{cta_primary}"
COMPOSITION HERO :
- Respecte STRICTEMENT le Hero variant de l'archétype Local Pulse ci-dessus.
- Photo principale disponible : {hero_photo}
- Tu peux l'utiliser dans une fenêtre image, une tuile bento, un split, un collage ou un média éditorial.
- N'utilise un hero background plein écran QUE si le brief sectoriel le justifie explicitement.
- Au-dessus de la ligne de flottaison, montre au moins UNE preuve ou action utile : note Google, horaires, réservation, prix/service phare, disponibilité, téléphone ou devis.
- Utilise data-lp-card sur les cartes importantes, data-lp-reveal sur les éléments à révéler, .lp-media sur les médias interactifs, .lp-bento/.lp-rail quand pertinent.
- Les arrondis, espacements, formes d'images et micro-interactions doivent refléter la catégorie et non un template universel.
- Alterne les rythmes visuels : bento, split, éditorial, masonry, rail horizontal, bloc utility/sticky.
- Le mobile doit avoir sa propre composition logique, pas seulement un empilement des colonnes desktop.

SECTIONS : générer CHAQUE section dans l'ordre {' → '.join(sections_order)}
IMAGES : pour chaque <img>, utilise les URLs de la liste ci-dessus. Photo 1 = hero/principal, Photos 2-4 = about/ambiance, Photos 3-8 = galerie.
MAPS : <iframe src="https://maps.google.com/maps?q={encoded_address}&output=embed" width="100%" height="300" style="border:0;border-radius:1rem;" loading="lazy"></iframe>
WHATSAPP : bouton fixe bas-droite → https://wa.me/{whatsapp or '+33600000000'}
FOOTER : fond sombre, logo, adresse, tél, liens, © {name} 2026

QUALITÉ : mobile-first, data-aos sur chaque section, hover sur tous les éléments, textes en français.

COMMENCE DIRECTEMENT par <!DOCTYPE html>"""

        self._push_log("L'Ingénieur",
            f"🏗️ Génération HTML **{template_name}** pour **{name}**...", "chat")

        html_chunks = []
        token_batch = []
        token_count = 0

        system_html = "Tu génères uniquement du HTML valide. Commence par <!DOCTYPE html>. Aucun markdown, aucun commentaire."

        # Try providers in order for HTML generation. A generator may raise only
        # when iteration starts, so the fallback must wrap consumption, not just
        # generator construction.
        streamed = False
        last_stream_error = None
        for provider in PROVIDERS:
            name = provider["name"]
            if name in self._disabled_providers:
                continue

            provider_chunks = []
            provider_batch = []
            provider_count = 0
            try:
                for text in self._stream_provider(provider, prompt, system_html):
                    if text:
                        provider_chunks.append(text)
                        provider_batch.append(text)
                        provider_count += 1
                        if provider_count % 8 == 0:
                            self._push_log("L'Ingénieur", "".join(provider_batch), "stream_token")
                            provider_batch = []

                if provider_batch:
                    self._push_log("L'Ingénieur", "".join(provider_batch), "stream_token")

                html_chunks = provider_chunks
                token_count = provider_count
                streamed = True
                break
            except Exception as e:
                kind = self._provider_error_kind(e)
                if kind and not provider_chunks:
                    self._disabled_providers.add(name)
                    label = "quota" if kind == "quota" else "indisponible"
                    self._push_log("Système", f"⏭️ HTML: {name} {label} → suivant...", "system")
                    last_stream_error = e
                    continue
                raise

        if not streamed:
            raise last_stream_error or RuntimeError("Tous les providers ont échoué pour la génération HTML")

        if token_batch:
            self._push_log("L'Ingénieur", "".join(token_batch), "stream_token")

        full_html = "".join(html_chunks)

        # Strip markdown fences if Gemini wraps output
        full_html = re.sub(r'^```(?:html)?\s*', '', full_html.strip())
        full_html = re.sub(r'\s*```$', '', full_html.strip())

        # Le modèle peut ignorer la liste de photos : on garantit que celles du client sont affichées.
        assets = client_assets(biz)
        full_html, placed = enforce_client_photos(full_html, assets["photos"], assets["logo"])
        full_html = enforce_client_logo(full_html, assets["logo"], client_info.get("name") or biz.get("name") or "")
        if placed:
            self._push_log("L'Ingénieur", f"🖼️ {placed} photo(s) du client placée(s) dans le site.", "chat")

        self._push_log("L'Ingénieur",
            f"✅ Site généré ! {len(full_html):,} caractères.", "chat")
        return full_html

    # ──────────────────────────────────────────────────────────────
    #  TEMPLATE ENGINE — structured slot extraction + Jinja2 render
    # ──────────────────────────────────────────────────────────────

    # Design V2 est l'unique chemin de génération (les gabarits Jinja ont été retirés).


    def _client_prompt_block(self) -> str:
        """Informations et médias fournis par le client : prioritaires sur l'analyse automatique."""
        assets = client_assets(self.business_data)
        info = assets["info"]
        web_block = self._web_collected_block()
        if not (info or assets["videos"] or assets["logo"]):
            return web_block
        lines = ["════ DONNÉES FOURNIES PAR LE CLIENT (PRIORITAIRES : elles remplacent toute autre source) ════"]
        labels = {"name": "Nom", "phone": "Téléphone", "whatsapp": "WhatsApp", "address": "Adresse",
                  "description": "Présentation (à reprendre fidèlement)"}
        lines += [f"{label} : {info[k]}" for k, label in labels.items() if info.get(k)]
        if info.get("services"):
            lines.append("Services / prestations (une carte par service, sans en inventer d'autres) : "
                         + " · ".join(info["services"]))
        if info.get("hours"):
            days = []
            for h in info["hours"]:
                if isinstance(h, dict) and h.get("day"):
                    days.append(f"{h['day']} : fermé" if h.get("closed")
                                else f"{h['day']} : {h.get('open', '')}–{h.get('close', '')}")
            if days:
                lines.append("Horaires (section horaires obligatoire) : " + " | ".join(days))
        if info.get("social"):
            lines.append("Réseaux sociaux (icônes cliquables dans le footer) : "
                         + " | ".join(f"{k} {v}" for k, v in info["social"].items()))
        if assets["logo"]:
            lines.append(f"Logo (dans la nav et le footer, <img> hauteur 40px) : {assets['logo']}")
        if assets["videos"]:
            lines.append("Vidéos du client (à intégrer avec <video controls muted playsinline preload=\"metadata\">) : "
                         + " | ".join(assets["videos"]))
        if assets["photos"]:
            lines.append(f"Les {len(assets['photos'])} premières photos de la liste PHOTOS sont celles du client : "
                         "utilise-les en priorité (hero, présentation, galerie).")
        return "\n".join(lines) + "\n" + web_block

    def _web_collected_block(self) -> str:
        """Carte et infos lues sur les réseaux publics du commerce (Facebook / Instagram)."""
        return web_collected_prompt(self.business_data)

    def _reviews_prompt_block(self) -> str:
        """Avis Google publics réels, pour la section témoignages (jamais d'avis inventé)."""
        reviews = [r for r in (self.business_data.get("reviews") or [])
                   if isinstance(r, dict) and (r.get("rating") or 0) >= 4 and (r.get("text") or "").strip()]
        if not reviews:
            return ("════ AVIS CLIENTS ════\nAucun avis Google exploitable : n'invente AUCUN témoignage, "
                    "remplace la section par un appel à laisser un avis.\n")
        lines = ["════ AVIS GOOGLE RÉELS (section témoignages : cite-les tels quels, prénom + note, n'en invente aucun) ════"]
        for r in reviews[:6]:
            author = (r.get("author") or r.get("author_name") or "Client").split(" ")[0]
            lines.append(f'- {author} ({r.get("rating")}★) : "{r["text"].strip()[:280]}"')
        return "\n".join(lines) + "\n"

    def _extract_content_slots(self, prep_data: dict) -> dict:
        """LLM call to produce structured content slots from real business data."""
        biz = self.business_data
        profile = self.sector_profile
        report = prep_data.get("report", "")[:2000]
        reviews_raw = biz.get("reviews", [])

        # Build reviews block for the prompt
        positive = [r for r in reviews_raw if (r.get("rating") or 0) >= 4]
        if positive:
            reviews_block = "\n".join(
                f'- {r["author"]} ({r["rating"]}★, {r.get("date","récemment")}): "{r["text"][:300]}"'
                for r in positive[:10]
            )
        else:
            reviews_block = "Aucun avis client vérifié disponible — n'invente aucun témoignage."

        prompt = f"""Tu es un expert copywriter marketing local. Génère le contenu structuré pour le site de ce commerce.

COMMERCE : {biz.get("name")} | {biz.get("address", "")}
SECTEUR : {profile["label"]}
NOTE GOOGLE : {biz.get("rating", 4.0)}/5 ({biz.get("user_ratings_total", 0)} avis)
SITE WEB EXISTANT : {biz.get("website", "aucun")}
RAPPORT : {report}

AVIS GOOGLE POSITIFS (utilise-les TOUS comme témoignages) :
{reviews_block}

Réponds UNIQUEMENT avec du JSON valide (pas de markdown, pas de texte avant/après) :
{{
  "hero": {{
    "tagline": "Accroche max 8 mots, percutante et mémorable",
    "subtitle": "Phrase descriptive 12-15 mots qui explique la valeur unique"
  }},
  "about": {{
    "text": "Paragraphe 3-4 phrases chaleureux sur le savoir-faire, l'histoire, l'ancrage local",
    "highlight": "1 chiffre ou fait fort (ex: Artisan depuis 1987 · 500 clients fidèles)"
  }},
  "offerings": [
    {{
      "category": "Nom de catégorie",
      "emoji": "emoji pertinent",
      "items": [
        {{"name": "Nom précis", "price": "X.XX€", "desc": "Description courte appétissante"}}
      ]
    }}
  ],
  "testimonials": [
    {{"text": "Texte verbatim ou synthèse fidèle", "author": "Prénom N.", "rating": 5, "date": "Il y a X semaines"}}
  ],
  "stats": [
    {{"value": "4.5★", "label": "Note Google"}},
    {{"value": "523", "label": "Avis clients"}},
    {{"value": "Depuis 1987", "label": "Savoir-faire"}}
  ]
}}

RÈGLES OBLIGATOIRES :
- offerings : {profile["special_instructions"]}
- Génère TOUTES les catégories pertinentes pour ce secteur avec des prix typiques France
- testimonials : reprends uniquement les avis positifs réels fournis. S'il n'y en a pas, retourne []
- stats[2] : utilise une ancienneté uniquement si elle est explicitement sourcée, sinon mets "Qualité · Proximité"
- Tout en FRANÇAIS sauf les noms propres"""

        self._push_log("Le Rédacteur", f"✍️ Extraction du contenu structuré pour **{biz.get('name')}**...", "chat")
        try:
            raw = self._call(prompt, max_tokens=3000)
            # Strip markdown code fences
            raw = re.sub(r'^```(?:json)?\s*', '', raw.strip())
            raw = re.sub(r'\s*```$', '', raw.strip())
            # Extract the outermost JSON object
            m = re.search(r'\{[\s\S]*\}', raw)
            json_str = m.group(0) if m else raw
            json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
            json_str = _sanitize_json_strings(json_str)
            slots = json.loads(json_str)
            self._push_log("Le Rédacteur", f"✅ Contenu extrait : {len(slots.get('offerings', []))} catégories · {len(slots.get('testimonials', []))} témoignages", "chat")
            return slots
        except Exception as e:
            self._push_log("Le Rédacteur", f"⚠️ Fallback contenu : {e}", "system")
            return {
                "hero": {"tagline": biz.get("name", ""), "subtitle": biz.get("address", "")},
                "about": {"text": f"Bienvenue chez {biz.get('name')}.", "highlight": ""},
                "offerings": [], "testimonials": [],
                "stats": [{"value": str(biz.get("rating", 4.0)), "label": "Note Google"},
                          {"value": str(biz.get("user_ratings_total", 0)), "label": "Avis"}],
            }

    def _inject_sector_animations(self, html: str) -> str:
        """Inject scroll-reveal animations and sector-specific visual effects into generated HTML."""
        if not html or '</body>' not in html:
            return html

        base_css = """
<style id="pulse-animations">
/* Scroll-reveal */
.pulse-reveal { opacity: 0; transform: translateY(28px); transition: opacity .65s ease, transform .65s ease; }
.pulse-reveal.visible { opacity: 1; transform: none; }
/* Card hover lift */
.card,[class*="card"],[class*="service"],[class*="feature"] {
    transition: transform .25s ease, box-shadow .25s ease;
}
.card:hover,[class*="card"]:hover,[class*="service"]:hover,[class*="feature"]:hover {
    transform: translateY(-4px);
    box-shadow: 0 12px 32px rgba(0,0,0,.15);
}
</style>"""

        smoke_css = """
<style id="pulse-smoke">
@keyframes pulseSmokeRise {
    0%   { transform: translateY(0) scale(.6); opacity: .5; }
    40%  { opacity: .3; }
    100% { transform: translateY(-130px) scale(2); opacity: 0; }
}
.pulse-smoke-wrap {
    position:absolute; bottom:0; left:0; width:100%; height:200px;
    pointer-events:none; overflow:hidden; z-index:2;
}
.pulse-smoke-puff {
    position:absolute; bottom:0; border-radius:50%;
    background: radial-gradient(circle, rgba(255,255,255,.2) 0%, rgba(160,160,160,.07) 65%, transparent 100%);
    animation: pulseSmokeRise linear infinite;
}
.pulse-smoke-puff:nth-child(1){width:65px;height:65px;left:10%;animation-duration:4.6s;animation-delay:0s}
.pulse-smoke-puff:nth-child(2){width:48px;height:48px;left:27%;animation-duration:5.3s;animation-delay:1.2s}
.pulse-smoke-puff:nth-child(3){width:75px;height:75px;left:47%;animation-duration:4.9s;animation-delay:.6s}
.pulse-smoke-puff:nth-child(4){width:42px;height:42px;left:66%;animation-duration:5.8s;animation-delay:1.9s}
.pulse-smoke-puff:nth-child(5){width:58px;height:58px;left:83%;animation-duration:4.3s;animation-delay:.3s}
</style>
<script>
(function(){
    var hero=document.querySelector('[class*="hero"],[class*="banner"],[class*="cover"],header,section');
    if(hero&&!hero.querySelector('.pulse-smoke-wrap')){
        var cs=window.getComputedStyle(hero);
        if(cs.position==='static')hero.style.position='relative';
        var d=document.createElement('div');
        d.className='pulse-smoke-wrap';
        d.innerHTML='<div class="pulse-smoke-puff"></div><div class="pulse-smoke-puff"></div><div class="pulse-smoke-puff"></div><div class="pulse-smoke-puff"></div><div class="pulse-smoke-puff"></div>';
        hero.appendChild(d);
    }
})();
</script>"""

        steam_css = """
<style id="pulse-steam">
@keyframes pulseSteamRise {
    0%  {transform:translateY(0) scaleX(1);opacity:.5}
    50% {transform:translateY(-55px) scaleX(1.4);opacity:.22}
    100%{transform:translateY(-110px) scaleX(.8);opacity:0}
}
.pulse-steam-wrap {
    position:absolute; bottom:18px; left:50%; transform:translateX(-50%);
    pointer-events:none; display:flex; gap:12px; z-index:2;
}
.pulse-steam-wisp {
    width:7px; border-radius:4px;
    background:rgba(255,255,255,.35);
    animation:pulseSteamRise ease-in-out infinite;
}
.pulse-steam-wisp:nth-child(1){height:42px;animation-duration:2.9s;animation-delay:0s}
.pulse-steam-wisp:nth-child(2){height:52px;animation-duration:3.3s;animation-delay:.7s}
.pulse-steam-wisp:nth-child(3){height:36px;animation-duration:2.6s;animation-delay:1.4s}
</style>
<script>
(function(){
    var hero=document.querySelector('[class*="hero"],[class*="banner"],header,section');
    if(hero&&!hero.querySelector('.pulse-steam-wrap')){
        var cs=window.getComputedStyle(hero);
        if(cs.position==='static')hero.style.position='relative';
        var d=document.createElement('div');
        d.className='pulse-steam-wrap';
        d.innerHTML='<div class="pulse-steam-wisp"></div><div class="pulse-steam-wisp"></div><div class="pulse-steam-wisp"></div>';
        hero.appendChild(d);
    }
})();
</script>"""

        reveal_js = """
<script>
(function(){
    var sel='section,article,h2,h3,[class*="card"],[class*="service"],[class*="feature"],[class*="about"],[class*="gallery"] img,[class*="gallery"] > *';
    document.querySelectorAll(sel).forEach(function(el){
        if(!el.classList.contains('pulse-reveal'))el.classList.add('pulse-reveal');
    });
    var io=new IntersectionObserver(function(entries){
        entries.forEach(function(e){
            if(e.isIntersecting){e.target.classList.add('visible');io.unobserve(e.target);}
        });
    },{threshold:0.1});
    document.querySelectorAll('.pulse-reveal').forEach(function(el){
        var r=el.getBoundingClientRect();
        if(r.top<window.innerHeight){el.classList.add('visible');}
        else{io.observe(el);}
    });
})();
</script>"""

        design_v2 = build_runtime_effects(getattr(
            self, "site_design", resolve_site_design([], "", "")
        ))

        if self.sector == "restaurant":
            inject = design_v2 + base_css + smoke_css + reveal_js
        elif self.sector == "cafe":
            inject = design_v2 + base_css + steam_css + reveal_js
        else:
            inject = design_v2 + base_css + reveal_js

        return html.replace('</body>', inject + '\n</body>', 1)

    def run_build_crew(self, prep_data: dict) -> dict:
        # ── Build photo list (shared between template & LLM paths) ──
        # Priorité : photos du client (espace client) → fiche Google → photos des avis Google → FAL AI → Pexels
        biz_photos = [p for p in (self.business_data.get("photos") or [])
                      if isinstance(p, str) and p.startswith("http")]
        review_photos = [
            photo.get("url", "") for review in (self.business_data.get("reviews") or [])
            for photo in (review.get("photos") or [])
            if photo.get("url", "").startswith("http")
        ]
        fallbacks  = SECTOR_UNSPLASH.get(self.sector, SECTOR_UNSPLASH["generic"])
        priority_photos = client_assets(self.business_data)["photos"] + biz_photos + review_photos
        fal_photos = []
        if len(priority_photos) < 3 and os.environ.get("FAL_KEY"):
            needed = max(0, 6 - len(priority_photos))
            self._push_log("Visions Artist",
                f"📸 {len(priority_photos)} photos disponibles — génération de {needed} images Flux AI...", "chat")
            fal_photos = self._generate_images_fal(needed)

        # Fallback Pexels : si solde FAL insuffisant OU toujours pas assez de photos
        pexels_photos = []
        _fal_balance_err = getattr(self, '_fal_balance_error', False)
        if (_fal_balance_err or len(priority_photos) + len(fal_photos) < 3) and os.environ.get("PEXELS_API_KEY"):
            needed2 = max(0, 6 - len(priority_photos) - len(fal_photos))
            reason = " (solde FAL insuffisant)" if _fal_balance_err else ""
            self._push_log("Visions Artist",
                f"🔎 Recherche Pexels de {needed2} images{reason}...", "chat")
            pexels_photos = self._generate_images_pexels(needed2)

        def _proxify(url: str) -> str:
            if url.startswith("/photo"):
                return url
            if "places.googleapis.com" in url or "maps.googleapis.com" in url:
                return f"/photo?url={urllib.parse.quote(url, safe='')}"
            return url

        # Deduplicate while preserving order (biz → reviews → fal → pexels), then pad with fallbacks
        _seen: set = set()
        _unique: list = []
        for _p in (priority_photos + fal_photos + pexels_photos):
            if _p not in _seen:
                _seen.add(_p)
                _unique.append(_p)
        for _p in fallbacks:
            if len(_unique) >= 10:
                break
            if _p not in _seen:
                _seen.add(_p)
                _unique.append(_p)
        raw_photos = _unique[:10]

        # Design V2 is the single generation path for every sector.
        # This avoids the removed legacy Jinja templates (gastro_noir, etc.).
        html = self._generate_html_streaming(prep_data, all_photos=raw_photos)


        # Inject scroll-reveal + sector animations (smoke for restaurant, steam for cafe)
        html = self._inject_sector_animations(html)
        html = inject_seo_head(html, self._seo_context(), self.sector_profile["label"])

        self._push_log("Le Closer",
            f"📧 Rédaction de l'email de prospection...", "chat")

        biz        = self.business_data
        report     = prep_data.get("report", "")[:600]
        copywrite  = prep_data.get("copywriting", "")[:250]

        has_website = bool(biz.get("website"))
        website_line = f"Site actuel : {biz.get('website')}" if has_website \
                       else "Site actuel : aucun site détecté"

        owner_first = biz.get("owner_first_name", "") or ""
        owner_last  = biz.get("owner_last_name", "")  or ""
        owner_name  = (owner_first + " " + owner_last).strip()
        salutation  = owner_first.strip() if owner_first else ""
        salut_line  = (f'Commence OBLIGATOIREMENT par "Bonjour {salutation}," seul sur la première ligne.'
                       if salutation else
                       'Commence OBLIGATOIREMENT par "Bonjour," seul sur la première ligne.')
        has_reviews = biz.get('user_ratings_total', 0) > 0
        rating_line = f"{biz.get('rating')}/5 ({biz.get('user_ratings_total')} avis Google)" if has_reviews else "sans fiche Google visible"
        score       = biz.get("potential_score", 0)

        email_prompt = f"""Tu es Ludovic, fondateur de Pulse Locale PME. Tu as déjà préparé une démo de site personnalisée pour ce commerce. Ton objectif est d'obtenir UNE action : que le gérant ouvre la démo ou te réponde. Écris comme un humain qui a réellement regardé son commerce, pas comme une brochure commerciale.

COMMERCE : {self._display_name()} | {self.sector_profile['label']} | {biz.get('address', '')}
GOOGLE : {rating_line} | Score digital : {score:.1f}/10
{website_line}
CONTEXTE CLÉ : {report}

STRUCTURE — 9 à 12 lignes MAX :

{salut_line}

1. Une accroche réellement spécifique au commerce, uniquement à partir des faits fournis.
2. En une phrase, montre l'opportunité concrète : mieux convertir les personnes qui cherchent déjà ce type de commerce localement.
3. Explique que tu as préparé une démo personnalisée pour eux. Ne dis pas juste "beau et professionnel" : cite 1 ou 2 éléments concrets visibles dans la démo si les données le permettent.
4. Explique le bénéfice zéro-effort : Pulse Locale PME s'occupe de la mise en ligne et du suivi, eux gardent leur activité.
5. CTA simple : "Jetez un œil à la démo ci-dessous. Si elle vous plaît, répondez à ce mail et je vous explique la suite en 10 minutes."

IMPORTANT :
- Le tarif et le lien de paiement seront ajoutés automatiquement après ton texte : n'en cite aucun.
- NE PRÉSENTE PAS les 3 formules.
- Aucune fausse urgence, aucune pression, aucun "offre limitée".
- Pas de phrase creuse du type "votre site est beau et professionnel".
- Pas de promesse de résultat ou de concurrent imaginaire.
- Ton humain, direct, chaleureux, crédible.
- VOUVOIEMENT.
- Sans objet, HTML, JSON, numéros de ligne.

{SALES_EMAIL_RULES}"""

        retry_email_prompt = f"""Email de prospection COURT (14-16 lignes) en français pour {self._display_name()} ({self.sector_profile['label']}).

{salut_line}
Accroche spécifique → opportunité concrète → une démo personnalisée est déjà prête → Pulse Locale PME gère la mise en ligne et le suivi → invitez simplement le gérant à ouvrir la démo et à répondre s'il souhaite avancer. Aucun tarif dans le corps de l'email.

Terminer OBLIGATOIREMENT par :
"Bonne journée,
Ludovic
Fondateur — Pulse Locale PME"

VOUVOIEMENT OBLIGATOIRE. 14-16 lignes. Aucun préfixe L1:/L2:, aucun JSON.

{SALES_EMAIL_RULES}"""

        email_text = self._generate_sales_email(email_prompt, retry_email_prompt)
        email_text = self._finalize_sales_email(email_text)
        return {"html": html, "email": email_text}

    def _sanitize_sales_email(self, email_text: str) -> str:
        """Remove technical and Markdown artefacts, then normalise the signature to SALES_EMAIL_SIGNATURE."""
        text = (email_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        text = re.sub(r'-*\s*EMAIL CONTENT\s*(?:START|END)?\s*-*', '', text, flags=re.I)

        # Markdown links and bracketed URLs become plain URLs; other placeholders are dropped.
        text = re.sub(r'\[[^\[\]\n]*\]\((https?://[^\s)]+)\)', r'\1', text)
        text = re.sub(r'\[\s*(https?://[^\]\s]+)\s*\]', r'\1', text)
        text = re.sub(r'\*\*([^*\n]+)\*\*', r'\1', text)
        text = re.sub(r'\[[^\[\]\n]*\]', '', text)
        text = re.sub(r'\{[^{}\n]*\}', '', text)
        text = re.sub(r'[\[\]{}]', '', text)

        cleaned = []
        for raw_line in text.split("\n"):
            line = raw_line.strip()

            # Remove internal line labels such as L6:, Line 4:, Ligne 3:
            line = re.sub(r'^(?:L|LINE|LIGNE)\s*\d+\s*[:.\-)]+\s*', '', line, flags=re.I)
            line = re.sub(r'^#{1,6}\s*', '', line)

            # Pipe-separated lists and Gmail draft payloads are tool output, never email text.
            if "|" in line or re.search(r'Gmail Draft', line, re.I):
                continue

            # Strip a simple quoted-list representation.
            if len(line) >= 2 and line.startswith('"'):
                line = line.lstrip('"').rstrip('",').strip()

            line = re.sub(r'^\s*,\s*', '', line)
            line = re.sub(r'\s+,', ',', line)
            line = re.sub(r'[ \t]{2,}', ' ', line)
            cleaned.append(line.rstrip())

        text = "\n".join(cleaned)
        text = re.sub(r'\n{3,}', '\n\n', text)
        body = _strip_sales_signoff(text)
        if not body:
            return SALES_EMAIL_SIGNATURE
        return body + "\n\n" + SALES_EMAIL_SIGNATURE

    def _with_demo_link(self, email_text: str, demo_url: str) -> str:
        """Sanitize the email and make sure it contains the demo link once, as a clean URL."""
        text = self._sanitize_sales_email(email_text)
        if not demo_url:
            return text
        body = _strip_sales_signoff(text)
        body = re.sub(r'https?://[\w.-]*vercel\.app(?:/\S*)?', demo_url, body)
        if demo_url not in body:
            body = body.rstrip() + "\n\n👉 Votre démo est ici :\n" + demo_url
        return body + "\n\n" + SALES_EMAIL_SIGNATURE

    def _demo_link(self) -> str:
        """Lien de démo de l'email : site Vercel une fois déployé, sinon page de démo publique."""
        biz = self.business_data
        return (biz.get("deployment_url") or "").strip() or public_demo_url(biz.get("business_id") or "")

    def _display_name(self) -> str:
        return display_business_name(self.business_data.get("name") or "") or "votre établissement"

    def _fallback_sales_email(self, demo_url: str, owner_first: str) -> str:
        """Short, safe template used only when the model output stays invalid after one retry."""
        biz = self.business_data
        name = self._display_name()
        greeting = f"Bonjour {owner_first}," if owner_first else "Bonjour,"
        rating, reviews = biz.get("rating") or 0, int(biz.get("user_ratings_total") or 0)
        if rating and reviews:
            score = str(round(float(rating), 1)).replace(".", ",")
            praise = ", vos clients vous apprécient" if float(rating) >= 4.2 else ""
            hook = f"J'ai regardé votre fiche Google : {score}/5 sur {reviews} avis{praise}."
        else:
            hook = "J'ai regardé votre présence en ligne."
        lines = [
            greeting,
            "",
            hook,
            SECTOR_EMAIL_BENEFIT.get(getattr(self, "sector", ""), DEFAULT_EMAIL_BENEFIT),
            "",
            f"Je vous ai donc préparé un site de démonstration pour {name}, à partir des informations "
            "publiques de votre établissement. Pulse Locale PME s'occupe de la mise en ligne et du suivi : "
            "vous n'avez rien à gérer.",
            "",
        ]
        if demo_url:
            lines += ["Vous pouvez le découvrir ici :", demo_url, ""]
        lines += [
            "Si le site vous plaît, répondez simplement à ce mail et je vous explique la suite en 10 minutes.",
            "",
            SALES_EMAIL_SIGNATURE,
        ]
        return "\n".join(lines)

    def _generate_sales_email(self, email_prompt: str, retry_prompt: str) -> str:
        """Generate, validate and retry once. Broken output is never stored: a safe template replaces it."""
        biz = self.business_data
        demo_url = self._demo_link()
        owner_first = (biz.get("owner_first_name") or "").strip()
        attempts = ((email_prompt, 2000), (retry_prompt, 1500))

        for attempt, (prompt, max_tokens) in enumerate(attempts, start=1):
            try:
                candidate = self._with_demo_link(self._call(prompt, max_tokens=max_tokens), demo_url)
            except Exception as e:
                self._push_log("Le Closer", f"⚠️ Email simplifié : {e}", "chat")
                break
            problems = is_sales_email_valid(candidate, demo_url, owner_first)
            if not problems:
                self._push_log("Le Closer", "✅ Email de prospection personnalisé prêt.", "chat")
                return candidate
            retry_note = " — nouvelle tentative..." if attempt < len(attempts) else ""
            self._push_log("Le Closer", f"⚠️ Email rejeté ({', '.join(problems)}){retry_note}", "system")

        self._push_log("Le Closer", "⚠️ Email de secours utilisé : aucune version valide générée.", "system")
        return self._fallback_sales_email(demo_url, owner_first)

    def _finalize_sales_email(self, email_text: str) -> str:
        """Keep the first email short: demo first, one recommended plan, one checkout CTA."""
        biz = self.business_data
        demo_url = self._demo_link()
        text = self._with_demo_link(email_text, demo_url)
        payment_links = biz.get("payment_links") or {}
        recommended = self._recommended_sales_plan()
        slug = recommended.get("slug")
        checkout_url = payment_links.get(slug) if slug else None

        ps = receptionist_ps(getattr(self, "sector", ""))

        footer = "\n\n" + prospect_footer(biz.get("business_id") or "")
        if not (recommended and checkout_url):
            body = _strip_sales_signoff(text)
            return self._sanitize_sales_email(body + "\n\n" + ps + "\n\n" + SALES_EMAIL_SIGNATURE) + footer

        plan_name = recommended.get("name")
        price = recommended.get("price")
        summary = recommended.get("summary") or recommended.get("positioning") or ""
        cta = [
            "",
            f"Pour votre situation, je vous recommande la formule {plan_name} à {price} € HT / mois, sans frais de création ni engagement.",
        ]
        if summary:
            cta.append(summary)
        cta.extend([
            f"👉 Activer {plan_name} :",
            checkout_url,
            "Sans engagement · paiement sécurisé par Stripe.",
        ])

        body = _strip_sales_signoff(text)
        return self._sanitize_sales_email(
            body + "\n\n" + "\n".join(cta) + "\n\n" + ps + "\n\n" + SALES_EMAIL_SIGNATURE) + footer

    def _sales_email_has_artifacts(self, email_text: str) -> bool:
        """Return True when obvious technical artefacts are still present."""
        text = email_text or ""
        patterns = (
            r'(?m)^\s*(?:L|LINE|LIGNE)\s*\d+\s*[:.\-)]',
            r'(?m)^\s*[\[\]{}]\s*,?\s*$',
            r'---\s*EMAIL CONTENT',
        )
        return any(re.search(pattern, text, flags=re.I) for pattern in patterns)

    def _recommended_sales_plan(self) -> dict:
        """Choose one offer to present in the first-touch sales email."""
        catalog = self.business_data.get("plan_catalog") or []
        by_slug = {p.get("slug"): p for p in catalog if p.get("slug")}
        score = float(self.business_data.get("opportunity_score") or 0)

        if score >= 85 and by_slug.get("elite"):
            return by_slug["elite"]
        if score < 65 and by_slug.get("starter"):
            return by_slug["starter"]
        return by_slug.get("pro") or by_slug.get("starter") or (catalog[0] if catalog else {})

    def run_email_only(self, prep_data: dict) -> str:
        """Regenerate only the prospection email without rebuilding the site."""
        biz        = self.business_data
        report     = prep_data.get("report", "")[:600]
        copywrite  = prep_data.get("copywriting", "")[:250]

        has_website = bool(biz.get("website"))
        website_line = f"Site actuel : {biz.get('website')}" if has_website \
                       else "Site actuel : aucun site détecté"

        owner_first = biz.get("owner_first_name", "") or ""
        salutation  = owner_first.strip() if owner_first else ""
        salut_line  = (f'Commence OBLIGATOIREMENT par "Bonjour {salutation}," seul sur la première ligne.'
                       if salutation else
                       'Commence OBLIGATOIREMENT par "Bonjour," seul sur la première ligne.')
        has_reviews = biz.get('user_ratings_total', 0) > 0
        rating_line = f"{biz.get('rating')}/5 ({biz.get('user_ratings_total')} avis Google)" if has_reviews else "sans fiche Google visible"
        score       = biz.get("potential_score", 0)

        email_prompt = f"""Tu es Ludovic, fondateur de Pulse Locale PME. Tu as déjà préparé une démo de site personnalisée pour ce commerce. Ton objectif est d'obtenir UNE action : que le gérant ouvre la démo ou te réponde. Écris comme un humain qui a réellement regardé son commerce, pas comme une brochure commerciale.

COMMERCE : {self._display_name()} | {self.sector_profile['label']} | {biz.get('address', '')}
GOOGLE : {rating_line} | Score digital : {score:.1f}/10
{website_line}
CONTEXTE CLÉ : {report}

STRUCTURE — 9 à 12 lignes MAX :

{salut_line}

1. Une accroche réellement spécifique au commerce, uniquement à partir des faits fournis.
2. En une phrase, montre l'opportunité concrète : mieux convertir les personnes qui cherchent déjà ce type de commerce localement.
3. Explique que tu as préparé une démo personnalisée pour eux. Ne dis pas juste "beau et professionnel" : cite 1 ou 2 éléments concrets visibles dans la démo si les données le permettent.
4. Explique le bénéfice zéro-effort : Pulse Locale PME s'occupe de la mise en ligne et du suivi, eux gardent leur activité.
5. CTA simple : "Jetez un œil à la démo ci-dessous. Si elle vous plaît, répondez à ce mail et je vous explique la suite en 10 minutes."

IMPORTANT :
- Le tarif et le lien de paiement seront ajoutés automatiquement après ton texte : n'en cite aucun.
- NE PRÉSENTE PAS les 3 formules.
- Aucune fausse urgence, aucune pression, aucun "offre limitée".
- Pas de phrase creuse du type "votre site est beau et professionnel".
- Pas de promesse de résultat ou de concurrent imaginaire.
- Ton humain, direct, chaleureux, crédible.
- VOUVOIEMENT.
- Sans objet, HTML, JSON, numéros de ligne.

{SALES_EMAIL_RULES}"""

        retry_prompt = f"""Email de prospection COURT (14-16 lignes) en français pour {self._display_name()} ({self.sector_profile['label']}).

{salut_line}
Accroche spécifique → opportunité concrète → une démo personnalisée est déjà prête → Pulse Locale PME gère la mise en ligne et le suivi → invitez simplement le gérant à ouvrir la démo et à répondre s'il souhaite avancer. Aucun tarif dans le corps de l'email.

Terminer OBLIGATOIREMENT par :
"Bonne journée,
Ludovic
Fondateur — Pulse Locale PME"

VOUVOIEMENT OBLIGATOIRE. 14-16 lignes. Aucun préfixe L1:/L2:, aucun JSON.

{SALES_EMAIL_RULES}"""

        email_text = self._generate_sales_email(email_prompt, retry_prompt)
        email_text = self._finalize_sales_email(email_text)
        return email_text

    # ──────────────────────────────────────────────────────────────
    #  PHASE 3 — DEPLOY
    # ──────────────────────────────────────────────────────────────

    def _seo_context(self) -> dict:
        biz = self.business_data
        return {
            "name": biz.get("name"),
            "address": biz.get("address"),
            "phone": biz.get("phone"),
            "rating": biz.get("rating"),
            "user_ratings_total": biz.get("user_ratings_total"),
            "types": biz.get("types") or [],
            "business_id": biz.get("business_id"),
            "latitude": biz.get("latitude"),
            "longitude": biz.get("longitude"),
        }

    def run_deploy_crew(self, html_content: str) -> str:
        from backend.agents.tools import VercelDeployTool
        from backend.services.seo_head import (
            build_llms_txt, build_robots_txt, build_sitemap_xml, vercel_project_slug,
        )
        tool = VercelDeployTool()
        # Human-readable project name; repeated deployments update the same
        # business project instead of creating an opaque Google Place-ID project.
        project_name = self.business_data.get("name") or self.business_id or "local-pulse-site"
        label = self.sector_profile["label"]
        html_content = inject_seo_head(html_content, self._seo_context(), label)
        # Statistiques de l'espace client (visites, appels, WhatsApp, itinéraires).
        from backend.client_space_api import inject_tracking
        html_content = inject_tracking(html_content, self.business_id)
        site_url = f"https://{vercel_project_slug(project_name)}.vercel.app/"
        extra_files = {
            "robots.txt": build_robots_txt(site_url + "sitemap.xml"),
            "sitemap.xml": build_sitemap_xml(site_url),
            "llms.txt": build_llms_txt(self._seo_context(), label),
        }
        # La vidéo de présentation n'est plus publiée dans le site : elle sert à la prospection
        # (onglet Vidéo du cockpit, lien /presentation/{id} inséré dans l'email).
        return tool._run(html_content, project_name, extra_files=extra_files)

    def render_motion_video(self, site_html: str | None = None, site_url: str = "") -> tuple[bytes, float]:
        """Rend la présentation vidéo ; lève une exception en cas d'échec (onglet Vidéo du cockpit).

        Par défaut : showreel avant/après (showreel.py, Chromium) avec la capture du site actuel,
        celle du site généré et une scène « galerie » avec les vraies photos (client puis Google).
        Repli : ancienne présentation Pillow si Chromium n'est pas disponible.
        """
        from backend.services.motion_video import build_storyboard, fetch_hero_photo, render_presentation
        from backend.services.plans import PLAN_CATALOG
        from backend.services.showreel import ShowreelUnavailable, build_showreel, render_showreel

        catalog = [PLAN_CATALOG[slug] for slug in ("starter", "pro", "elite")]
        log = lambda msg: self._push_log("Motion Director", msg, "system")
        site_html = site_html or self.business_data.get("generated_html") or None
        try:
            # Vraies photos : celles du client (espace client) d'abord, puis celles de la fiche Google.
            from backend.services.showreel import fetch_photos
            candidates = client_assets(self.business_data)["photos"] + [
                p for p in (self.business_data.get("photos") or []) if isinstance(p, str)]
            photos = fetch_photos(candidates)
            if photos:
                log(f"🖼️ {len(photos)} photo(s) réelle(s) ajoutée(s) à la vidéo.")
            data = build_showreel(self.business_data, self.sector, catalog, new_url=site_url, photos=photos)
            return render_showreel(data, site_html, log=log)
        except ShowreelUnavailable as exc:
            log(f"Showreel indisponible ({exc}), présentation simple utilisée.")
        storyboard = build_storyboard(
            self.business_data,
            self.sector_profile["label"],
            catalog,
            cta=self.sector_profile.get("cta_primary", "Demander un devis"),
        )
        hero = fetch_hero_photo(self.business_data.get("photos") or [])
        return render_presentation(storyboard, hero, log=log)
