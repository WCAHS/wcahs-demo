#!/usr/bin/env python3
"""
Send the website's adoptable animals to Petfinder (shelter MN184).

Petfinder's import is a CSV data file plus photos, dropped on their FTP server:
  import/<shelter id>          the data file (no extension), a FULL replacement:
                               any imported listing missing from it is removed
  import/photos/<id>-N.jpg     photos for animal <id>
The column order and quirks are copied from the Petfinder publisher in ASM3
(~/Projects/asm3-test/src/asm3/publishers/petfinder.py), which follows
Petfinder's import spec. Breed names come from ASM3's mapping (breeds.json).

Animals sent = exactly what wcahs.org lists: not hidden, and either added by
hand in admin or with a ShelterLuv status starting with "Available".

Where the animals come from:
  CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID + D1_DATABASE_ID set -> the D1 database
  otherwise -> the public https://wcahs.org/api/pets
FTP login: PETFINDER_FTP_HOST (default members.petfinder.com),
           PETFINDER_FTP_USER (the shelter id), PETFINDER_FTP_PASSWORD

  upload.py --dry-run [--out DIR]   build the CSV + photos locally, no FTP
  upload.py --check                 log in to FTP and list import/, change nothing
  upload.py                         build and upload
"""
import argparse, csv, ftplib, io, json, os, re, sys, unicodedata
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = "https://wcahs.org"
UA = "WCAHS-Petfinder-Export/1.0"
MAX_PHOTOS = 3          # what ASM3 sends by FTP
MAX_PHOTO_PX = 1600

COLUMNS = ("ID,Internal,AnimalName,PrimaryBreed,SecondaryBreed,Sex,Size,Age,Desc,Type,Status,"
           "Shots,Altered,NoDogs,NoCats,NoKids,Housetrained,Declawed,specialNeeds,Mix,"
           "photo1,photo2,photo3,photo4,photo5,photo6,arrival_date,birth_date,"
           "primaryColor,secondaryColor,tertiaryColor,coat_length,"
           "adoption_fee,display_adoption_fee,adoption_fee_waived,"
           "special_needs_notes,no_other,no_other_note,tags").split(",")

PF_SPECIES = {"Dog", "Cat", "Rabbit", "Bird", "Horse", "Reptile", "Barnyard", "Small&Furry"}
# Petfinder's age bands (same as ASM3): under 1 yr Baby, under 3 Young, under 8 Adult
AGE_BANDS_DAYS = (365, 1095, 2920)

LISTED_SQL = ("SELECT * FROM animals WHERE (hidden IS NULL OR hidden = 0) "
              "AND (is_manual = 1 OR status LIKE 'Available%') ORDER BY name")

warnings = []


def warn(msg):
    warnings.append(msg)
    print("WARNING: " + msg, file=sys.stderr)


def http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------- loading animals ----------

def load_animals():
    tok, acct, db = (os.environ.get(k) for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "D1_DATABASE_ID"))
    if tok and acct and db:
        url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/d1/database/{db}/query"
        req = urllib.request.Request(url, data=json.dumps({"sql": LISTED_SQL}).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.load(r)
        if not body.get("success"):
            raise SystemExit("D1 query failed: %s" % body.get("errors"))
        print("Loaded animals from D1")
        return body["result"][0]["results"]
    print("Loaded animals from %s/api/pets" % SITE)
    return json.loads(http_get(SITE + "/api/pets"))["animals"]


def as_list(v):
    if isinstance(v, list):
        return v
    if not v:
        return []
    try:
        x = json.loads(v)
        return x if isinstance(x, list) else []
    except (ValueError, TypeError):
        return []


# ---------- field mapping ----------

def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


with open(os.path.join(HERE, "breeds.json")) as f:
    _BREEDS = json.load(f)
BREED_LOOKUP = {}
for _sp, _m in _BREEDS.items():
    d = BREED_LOOKUP.setdefault(_sp, {})
    for _name, _pf in _m.items():
        d[norm(_name)] = _pf
        d[norm(_pf)] = _pf


def pf_species(t):
    t = str(t or "").strip()
    if t in PF_SPECIES:
        return t
    low = t.lower()
    for s in PF_SPECIES:
        if s.lower() == low:
            return s
    return "Small&Furry"


def map_breed(species, name):
    table = BREED_LOOKUP.get(species, {})
    key = norm(re.sub(r"\bmix(ed)?\b", "", name, flags=re.I))
    return table.get(key, "")


def breeds_for(a, species):
    """-> (primary, secondary, is_mix)"""
    raw = str(a.get("breed") or "").strip()
    is_mix = bool(re.search(r"\bmix", raw, re.I)) or "/" in raw
    parts = [p.strip() for p in re.split(r"/|&|\bx\b|,", raw) if p.strip() and not re.fullmatch(r"mix(ed)?( breed)?", p.strip(), re.I)]
    primary = map_breed(species, parts[0]) if parts else ""
    secondary = map_breed(species, parts[1]) if len(parts) > 1 else ""
    if not primary:
        fallback = {"Dog": "Mixed Breed", "Cat": "Domestic Short Hair"}.get(species, "")
        if raw:
            warn("%s: breed %r has no Petfinder match, sending %r" % (a.get("name"), raw, fallback))
        primary = fallback
        if species == "Dog":
            is_mix = True
    if secondary == primary:
        secondary = ""
    return primary, secondary, is_mix


def parse_date(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def ymd(s):
    d = parse_date(s)
    return d.strftime("%Y-%m-%d") if d else ""


def age_band(a):
    dob = parse_date(a.get("dob"))
    if dob:
        if dob.tzinfo is None:
            dob = dob.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - dob).days
    else:
        days = int(a.get("age") or 0) * 30.4
    if days < AGE_BANDS_DAYS[0]:
        return "Baby"
    if days < AGE_BANDS_DAYS[1]:
        return "Young"
    if days < AGE_BANDS_DAYS[2]:
        return "Adult"
    return "Senior"


def size_code(a, species):
    s = str(a.get("size") or "").lower()
    if s.startswith(("x", "extra")):
        return "XL"
    for word, code in (("small", "S"), ("med", "M"), ("large", "L")):
        if s.startswith(word):
            return code
    if species == "Dog":
        try:
            w = float(a.get("weight") or 0)
        except ValueError:
            w = 0
        if w > 0:
            return "S" if w < 25 else "M" if w < 60 else "L" if w < 100 else "XL"
    return "M"  # mandatory for Petfinder; ASM3 sends M when unknown


def attr_flags(a):
    attrs = [str(x).lower() for x in as_list(a.get("attributes"))]

    def not_good(animal):  # "1" = not good with, "0" = good with, "" = unknown
        for t in attrs:
            if animal in t and re.search(r"\b(not|no)\b|only (pet|dog|cat)", t):
                return "1"
        for t in attrs:
            if "good with " + animal in t:
                return "0"
        return ""

    kids = not_good("kids")
    if not kids:
        kids = not_good("children")
    if not kids and any("adult" in t and "only" in t for t in attrs):
        kids = "1"
    house = "1" if any(re.search(r"litter ?box trained|house ?trained|potty trained", t) for t in attrs) else ""
    declawed = "1" if any("declaw" in t for t in attrs) else ""
    special = "1" if any("special needs" in t for t in attrs) else ""
    return not_good("dogs"), not_good("cats"), kids, house, declawed, special


SMART = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "..."}


def slugify(name):
    s = unicodedata.normalize("NFD", str(name or "").lower())
    s = re.sub(r"[̀-ͯ]", "", s)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "pet"


def description(a):
    text = str(a.get("description") or "").strip()
    url = "%s/pets/%s-%s" % (SITE, slugify(a.get("name")), a["id"])
    text += ("\n\n" if text else "") + ("To adopt, please apply on our website (the Petfinder inquiry "
                                        "form is not an application): " + url)
    for k, v in SMART.items():
        text = text.replace(k, v)
    # Petfinder wants line breaks as the HTML entity (as ASM3 sends them)
    return re.sub(r"\r\n|\r|\n", "&#10;", text)


def fee(a):
    try:
        f = float(a.get("adoption_fee"))
    except (TypeError, ValueError):
        return "", ""
    return ("%0.2f" % f, "1") if f > 0 else ("", "")


def row_for(a):
    species = pf_species(a.get("type"))
    primary, secondary, mix = breeds_for(a, species)
    no_dogs, no_cats, no_kids, house, declawed, special = attr_flags(a)
    fee_amt, fee_show = fee(a)
    altered = "1" if str(a.get("altered") or "").lower() in ("yes", "true", "1") else ""
    r = {c: "" for c in COLUMNS}
    r.update({
        "ID": str(a["id"]), "Internal": str(a["id"]), "AnimalName": str(a.get("name") or "").strip(),
        "PrimaryBreed": primary, "SecondaryBreed": secondary,
        "Sex": "F" if str(a.get("sex") or "").lower().startswith("f") else "M",
        "Size": size_code(a, species), "Age": age_band(a), "Desc": description(a),
        "Type": species, "Status": "A",
        # wcahs.org states every animal is spayed/neutered and vaccinated before adoption
        "Shots": "1", "Altered": altered,
        "NoDogs": no_dogs, "NoCats": no_cats, "NoKids": no_kids, "Housetrained": house,
        "Declawed": declawed, "specialNeeds": special, "Mix": "1" if mix else "",
        # photo1-6 stay blank: photos go up by FTP as <id>-N.jpg (ASM3's default)
        "arrival_date": ymd(a.get("intake_date")), "birth_date": ymd(a.get("dob")),
        "adoption_fee": fee_amt, "display_adoption_fee": fee_show,
    })
    return [r[c] for c in COLUMNS]


def build_csv(animals):
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\n")
    w.writerow(COLUMNS)
    for a in animals:
        w.writerow(row_for(a))
    return buf.getvalue()


# ---------- photos ----------

def photo_urls(a):
    urls = [u for u in as_list(a.get("photos")) if isinstance(u, str) and u]
    cover = a.get("cover_photo")
    if cover and cover not in urls:
        urls.insert(0, cover)
    out = []
    for u in urls:
        if u.startswith("/"):
            u = SITE + u
        if u not in out:
            out.append(u)
    return out[:MAX_PHOTOS]


def to_jpeg(data):
    try:
        from PIL import Image
    except ImportError:
        return data if data[:3] == b"\xff\xd8\xff" else None
    img = Image.open(io.BytesIO(data))
    try:
        from PIL import ImageOps
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    img = img.convert("RGB")
    img.thumbnail((MAX_PHOTO_PX, MAX_PHOTO_PX))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def photos_for(a):
    """-> list of (filename, jpeg bytes)"""
    files = []
    for u in photo_urls(a):
        try:
            jpg = to_jpeg(http_get(u))
        except Exception as e:
            warn("%s: photo %s failed: %s" % (a.get("name"), u, e))
            continue
        if not jpg:
            warn("%s: photo %s is not a JPEG and Pillow is missing, skipped" % (a.get("name"), u))
            continue
        files.append(("%s-%d.jpg" % (a["id"], len(files) + 1), jpg))
    if not files:
        warn("%s: no photos sent" % a.get("name"))
    return files


# ---------- FTP ----------

def ftp_login():
    host = os.environ.get("PETFINDER_FTP_HOST") or "members.petfinder.com"
    user, pw = os.environ.get("PETFINDER_FTP_USER"), os.environ.get("PETFINDER_FTP_PASSWORD")
    if not user or not pw:
        raise SystemExit("PETFINDER_FTP_USER and PETFINDER_FTP_PASSWORD must be set")
    ftp = ftplib.FTP(host, timeout=120)
    ftp.login(user, pw)
    ftp.set_pasv(True)
    print("Logged in to %s as %s" % (host, user))
    return ftp, user


def ensure_dir(ftp, name):
    try:
        ftp.mkd(name)
    except ftplib.error_perm:
        pass
    ftp.cwd(name)


def check():
    ftp, _ = ftp_login()
    print("Top level:", ftp.nlst())
    try:
        ftp.cwd("import")
        print("import/:", ftp.nlst())
    except ftplib.error_perm as e:
        print("No import/ folder yet (%s)" % e)
    ftp.quit()


def upload(animals, data_csv, photos):
    ftp, shelter_id = ftp_login()
    ensure_dir(ftp, "import")
    ensure_dir(ftp, "photos")
    try:
        existing = ftp.nlst()
    except ftplib.error_perm:
        existing = []
    # Replace every photo each run (ASM3 does the same per animal), which also
    # clears out photos of animals no longer listed.
    for name in existing:
        base = name.rsplit("/", 1)[-1]
        if base.lower().endswith(".jpg"):
            try:
                ftp.delete(base)
            except ftplib.error_perm as e:
                warn("could not delete old photo %s: %s" % (base, e))
    n = 0
    for files in photos.values():
        for name, data in files:
            ftp.storbinary("STOR " + name, io.BytesIO(data))
            n += 1
    print("Uploaded %d photos" % n)
    ftp.cwd("..")
    # The data file goes last, once its photos are in place.
    ftp.storbinary("STOR " + shelter_id, io.BytesIO(data_csv.encode("utf-8")))
    print("Uploaded data file import/%s (%d animals)" % (shelter_id, len(animals)))
    ftp.quit()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="build locally, do not upload")
    ap.add_argument("--check", action="store_true", help="test the FTP login only")
    ap.add_argument("--out", default="petfinder-out", help="folder for --dry-run output")
    args = ap.parse_args()

    if args.check:
        return check()

    animals = load_animals()
    print("%d animals listed on the website" % len(animals))
    data_csv = build_csv(animals)
    photos = {a["id"]: photos_for(a) for a in animals}

    if args.dry_run:
        os.makedirs(os.path.join(args.out, "photos"), exist_ok=True)
        with open(os.path.join(args.out, os.environ.get("PETFINDER_FTP_USER") or "MN184"), "w") as f:
            f.write(data_csv)
        for files in photos.values():
            for name, data in files:
                with open(os.path.join(args.out, "photos", name), "wb") as f:
                    f.write(data)
        print("Dry run: wrote %s" % os.path.abspath(args.out))
    else:
        upload(animals, data_csv, photos)

    for a in animals:
        print("  %s (%s, %s) %d photo(s)" % (a.get("name"), a.get("type"), a.get("breed"), len(photos[a["id"]])))
    if warnings:
        print("%d warning(s), see above" % len(warnings))


if __name__ == "__main__":
    main()
