#!/usr/bin/env python3
"""
Send the website's adoptable animals to Adopt-a-Pet (AutoUpload).

Adopt-a-Pet's AutoUpload (account set to "Animal Shelter Manager" format,
no column headers) reads from their FTP server:
  pets.csv            one row per animal, NO header row, a FULL replacement:
                      pets missing from it (and any added by hand) are removed
  import.cfg          the column/breed map (adoptapet-import.cfg here)
  photos/<id>-N.jpg   photo files, N = 1 is the main photo
Format, column order and values are copied from the Adopt-a-Pet publisher in
ASM3 (~/Projects/asm3-test/src/asm3/publishers/adoptapet.py). Animals, breeds
and attributes come from the same code as the Petfinder upload (upload.py).

Photos: downloaded from ShelterLuv and uploaded only when new or changed
(compared by file size), stale ones deleted. PNGs are converted to JPEG when
Pillow is installed, otherwise skipped.

FTP login: ADOPTAPET_FTP_HOST (default autoupload.adoptapet.com),
           ADOPTAPET_FTP_USER, ADOPTAPET_FTP_PASSWORD

  adoptapet.py --dry-run [--out DIR]   write pets.csv + import.cfg locally, no FTP
  adoptapet.py --check                 log in to FTP and list files, change nothing
  adoptapet.py                         build and upload
"""
import argparse, csv, ftplib, io, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import upload as pf  # noqa: E402  (shared loading and field mapping)

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_PHOTOS = 6

# Adopt-a-Pet's species names that differ from Petfinder's are mapped in import.cfg.
COLUMNS = ["Id", "Animal", "Breed", "Breed2", "Purebred", "Age", "Name", "Size", "Sex",
           "Description", "Status", "GoodWKids", "GoodWCats", "GoodWDogs", "SpayedNeutered",
           "ShotsCurrent", "Housetrained", "Declawed", "SpecialNeeds", "HairLength",
           "YouTubeVideoURL", "Birthdate", "Sizecurrent", "SizeUOM", "AdoptionFee",
           "Cratetrained", "HeartwormNegative", "HeartwormPositive", "Leashtrained",
           "IndoorOnly", "FIVPositive", "SpecialDietaryNeeds"]


def good_with(not_good_flag):
    # pf.attr_flags: "1" = NOT good with, "0" = good with, "" = unknown
    # Adopt-a-Pet:   "1" = good with,     "0" = not,       "" = unknown
    return {"1": "0", "0": "1"}.get(not_good_flag, "")


def hair_length(a, species):
    if species not in ("Cat", "Rabbit", "Small&Furry"):
        return ""
    b = str(a.get("breed") or "").lower()
    if "long" in b:
        return "Long"
    if "medium" in b and species != "Rabbit":
        return "Medium"
    return "Short"


def youtube(a):
    for u in pf.as_list(a.get("videos")):
        u = str(u)
        m = re.search(r"(?:watch\?v=|youtu\.be/|shorts/)([\w-]+)", u)
        if m and ("youtube" in u or "youtu.be" in u):
            return "https://www.youtube.com/watch?v=" + m.group(1)
    return ""


def mdy(s):
    d = pf.parse_date(s)
    return d.strftime("%m/%d/%Y") if d else ""


def row_for(a):
    species = pf.pf_species(a.get("type"))
    primary, secondary, mix = pf.breeds_for(a, species)
    no_dogs, no_cats, no_kids, house, declawed, special = pf.attr_flags(a)
    altered = str(a.get("altered") or "").lower() in ("yes", "true", "1")
    try:
        fee = int(float(a.get("adoption_fee") or 0))
    except ValueError:
        fee = 0
    try:
        weight = int(float(a.get("weight") or 0))
    except ValueError:
        weight = 0
    attrs = [str(x).lower() for x in pf.as_list(a.get("attributes"))]
    r = {c: "" for c in COLUMNS}
    r.update({
        "Id": str(a["id"]), "Animal": species, "Breed": primary,
        "Breed2": secondary if mix else "", "Purebred": "0" if mix else "1",
        "Age": pf.age_band(a), "Name": str(a.get("name") or "").strip(),
        # ASM3 leaves size blank for anything but dogs and cats (Adopt-a-Pet rejects it)
        "Size": pf.size_code(a, species) if species in ("Dog", "Cat") else "",
        "Sex": "F" if str(a.get("sex") or "").lower().startswith("f") else "M",
        "Description": pf.description(a, "Adopt-a-Pet", "<br>"), "Status": "Available",
        "GoodWKids": good_with(no_kids), "GoodWCats": good_with(no_cats),
        "GoodWDogs": good_with(no_dogs),
        # wcahs.org states every animal is spayed/neutered and vaccinated before adoption
        "SpayedNeutered": "1" if altered else "0", "ShotsCurrent": "1",
        "Housetrained": "1" if house else "", "Declawed": "1" if declawed else "0",
        "SpecialNeeds": "1" if special else "0", "HairLength": hair_length(a, species),
        "YouTubeVideoURL": youtube(a), "Birthdate": mdy(a.get("dob")),
        "Sizecurrent": str(weight) if weight else "", "SizeUOM": "lbs" if weight else "",
        "AdoptionFee": str(fee) if fee > 0 else "",
        "Cratetrained": "1" if any("crate trained" in t for t in attrs) else "",
        "Leashtrained": "1" if any(re.search(r"leash trained|good on (a )?leash", t) for t in attrs) else "",
        "IndoorOnly": "1" if any("indoor only" in t for t in attrs) else "",
    })
    return [r[c] for c in COLUMNS]


def build_csv(animals):
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\n")
    for a in animals:  # no header row (account setting: "column headers: No")
        w.writerow(row_for(a))
    return buf.getvalue()


def import_cfg():
    with open(os.path.join(HERE, "adoptapet-import.cfg")) as f:
        return f.read()


# ---------- photos ----------

def as_jpeg(data, url):
    if data[:3] == b"\xff\xd8\xff":
        return data
    try:
        from PIL import Image
    except ImportError:
        pf.warn("%s is not a JPEG and Pillow is not installed, skipped" % url)
        return None
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return out.getvalue()
    except Exception as e:
        pf.warn("%s could not be converted to JPEG (%s), skipped" % (url, e))
        return None


def photo_files(a):
    """-> list of (filename, jpeg bytes), main photo first"""
    out = []
    for url in pf.photo_urls(a)[:MAX_PHOTOS]:
        try:
            data = as_jpeg(pf.http_get(url), url)
        except Exception as e:
            pf.warn("%s: photo download failed %s (%s)" % (a.get("name"), url, e))
            continue
        if data:
            out.append(("%s-%d.jpg" % (a["id"], len(out) + 1), data))
    return out


# ---------- FTP ----------

def ftp_login():
    host = (os.environ.get("ADOPTAPET_FTP_HOST") or "autoupload.adoptapet.com").strip()
    host = host.split("//")[-1].split("/")[0]  # tolerate a URL
    user = (os.environ.get("ADOPTAPET_FTP_USER") or "").strip()
    pw = (os.environ.get("ADOPTAPET_FTP_PASSWORD") or "").strip()
    if not user or not pw:
        raise SystemExit("ADOPTAPET_FTP_USER and ADOPTAPET_FTP_PASSWORD must be set")
    ftp = ftplib.FTP(host, timeout=120)
    ftp.login(user, pw)
    ftp.set_pasv(True)
    print("Logged in to %s" % host)
    return ftp


def remote_sizes(ftp):
    sizes = {}
    try:
        for name, facts in ftp.mlsd():
            if facts.get("type") == "file":
                sizes[name] = int(facts.get("size", -1))
    except ftplib.error_perm:
        for name in ftp.nlst():
            try:
                sizes[name] = ftp.size(name)
            except ftplib.error_perm:
                sizes[name] = -1
    return sizes


def check():
    ftp = ftp_login()
    print("Top level:", remote_sizes(ftp))
    try:
        ftp.cwd("photos")
        print("photos/:", sorted(remote_sizes(ftp)))
    except ftplib.error_perm as e:
        print("No photos/ folder (%s)" % e)
    ftp.quit()


def upload(animals, data_csv):
    files = {a["id"]: photo_files(a) for a in animals}
    ftp = ftp_login()
    try:
        ftp.mkd("photos")
    except ftplib.error_perm:
        pass
    ftp.cwd("photos")
    existing = remote_sizes(ftp)
    wanted = {name: data for fl in files.values() for name, data in fl}
    sent = 0
    for name, data in wanted.items():
        if existing.get(name) != len(data):
            ftp.storbinary("STOR " + name, io.BytesIO(data))
            sent += 1
    removed = 0
    for name in existing:
        if name.lower().endswith(".jpg") and name not in wanted:
            ftp.delete(name)
            removed += 1
    print("Photos: %d uploaded, %d unchanged, %d removed" % (sent, len(wanted) - sent, removed))
    ftp.cwd("..")
    # Photos first, then the map, then the data file (the import runs off pets.csv)
    ftp.storbinary("STOR import.cfg", io.BytesIO(import_cfg().encode("utf-8")))
    ftp.storbinary("STOR pets.csv", io.BytesIO(data_csv.encode("utf-8")))
    print("Uploaded pets.csv (%d animals) and import.cfg" % len(animals))
    ftp.quit()
    return files


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="build locally, do not upload")
    ap.add_argument("--check", action="store_true", help="test the FTP login only")
    ap.add_argument("--out", default="adoptapet-out", help="folder for --dry-run output")
    args = ap.parse_args()

    if args.check:
        return check()

    animals = pf.load_animals()
    print("%d animals listed on the website" % len(animals))
    data_csv = build_csv(animals)

    if args.dry_run:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, "pets.csv"), "w") as f:
            f.write(data_csv)
        with open(os.path.join(args.out, "import.cfg"), "w") as f:
            f.write(import_cfg())
        print("Dry run: wrote %s" % os.path.abspath(args.out))
        counts = {a["id"]: len(pf.photo_urls(a)[:MAX_PHOTOS]) for a in animals}
    else:
        counts = {k: len(v) for k, v in upload(animals, data_csv).items()}

    for a in animals:
        if not counts[a["id"]]:
            pf.warn("%s: no photos" % a.get("name"))
        print("  %s (%s, %s) %d photo(s)" % (a.get("name"), a.get("type"), a.get("breed"), counts[a["id"]]))
    if pf.warnings:
        print("%d warning(s), see above" % len(pf.warnings))


if __name__ == "__main__":
    main()
