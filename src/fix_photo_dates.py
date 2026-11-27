"""
Aligne date ET position des photos sur leur EXIF (regle du proprietaire :
une photo qui a un vrai EXIF s'affiche a la date et au lieu que dit l'EXIF).

Usage:  python src/fix_photo_dates.py            # n'ecrit RIEN, montre le diff
        python src/fix_photo_dates.py --commit   # applique

Pendant photo de `fix_video_dates.py` (meme cle de service, memes regles).
Deux defauts mesures le 2026-11-27 sur les 224 photos qui ont encore leur EXIF :

1. Neuf photos de Jehan prises les 14-15 aout etaient datees du 18 : l'envoi
   n'avait pas lu l'EXIF et avait mis l'heure d'ENVOI. Correction complete :
   `capturedAt` ET `date`.
2. Une photo de Dorvan prise le 9 aout a 00:11 (heure locale, +01:00) etait
   datee du 8 : l'instant etait juste, mais `date` avait ete calcule en UTC.
   Le jour affiche est celui du lieu de la prise de vue, donc on ne corrige
   que `date`.

L'EXIF `DateTimeOriginal` est une heure LOCALE. Avec `OffsetTimeOriginal`,
l'instant UTC est exact. Sans, on n'a que le jour local : on corrige alors
l'instant seulement si l'ecart depasse `MARGE_H` (un fuseau ne peut pas
l'expliquer), en le supposant UTC — l'Afrique de l'Ouest y est.

Les photos recompressees par l'app ont perdu leur EXIF : elles sont ignorees,
leur vraie date n'existe plus que sur le telephone de leur auteur.
"""
import argparse, datetime, json, os, struct, sys, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fetch_routes import fields, firebase_config, fs_list  # noqa: E402
from commun import dt_utc  # noqa: E402
from fix_video_dates import jeton  # noqa: E402

MARGE_H = 6
UTC = datetime.timezone.utc


def exif_dates(url):
    """(DateTimeOriginal, OffsetTimeOriginal, (lat, lng) ou None)."""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-131071"})
    b = urllib.request.urlopen(req, timeout=60).read()
    i = 2
    while i < len(b) - 4 and b[i] == 0xFF:
        m = b[i + 1]
        n = struct.unpack(">H", b[i + 2:i + 4])[0]
        seg = b[i + 4:i + 2 + n]
        if m == 0xE1 and seg[:6] == b"Exif\0\0":
            t = seg[6:]
            e = "<" if t[:2] == b"II" else ">"

            def ifd(o):
                k = struct.unpack(e + "H", t[o:o + 2])[0]
                out = {}
                for j in range(k):
                    a = o + 2 + 12 * j
                    tag, _, _, val = struct.unpack(e + "HHII", t[a:a + 12])
                    out[tag] = val
                    out[("raw", tag)] = t[a + 8:a + 12]
                return out

            def ratios(off):
                v = struct.unpack(e + "6I", t[off:off + 24])
                return [v[i] / v[i + 1] if v[i + 1] else 0 for i in (0, 2, 4)]
            d0 = ifd(struct.unpack(e + "I", t[4:8])[0])
            txt = lambda off, n: t[off:off + n].decode(errors="replace")  # noqa: E731
            quand = txt(d0[0x132], 19) if 0x132 in d0 else None
            dec = None
            if 0x8769 in d0:
                d1 = ifd(d0[0x8769])
                if 0x9003 in d1:
                    quand = txt(d1[0x9003], 19)
                if 0x9011 in d1:
                    dec = txt(d1[0x9011], 6)
            pos = None
            if 0x8825 in d0:
                g = ifd(d0[0x8825])
                if all(k in g for k in (1, 2, 3, 4)):
                    la, lo = ratios(g[2]), ratios(g[4])
                    lat = la[0] + la[1] / 60 + la[2] / 3600
                    lng = lo[0] + lo[1] / 60 + lo[2] / 3600
                    if g[("raw", 1)][:1] == b"S":
                        lat = -lat
                    if g[("raw", 3)][:1] == b"W":
                        lng = -lng
                    # 0,0 = balise GPS vide, pas une mesure (cf. validCoords).
                    if (lat, lng) != (0, 0) and abs(lat) <= 90 and abs(lng) <= 180:
                        pos = (round(lat, 6), round(lng, 6))
            return quand, dec, pos
        if m == 0xDA:
            break
        i += 2 + n
    return None, None, None


def ecrire(token, project, doc_id, date, quand=None, pos=None):
    champs = {"date": {"stringValue": date}}
    if quand:
        champs["capturedAt"] = {"timestampValue": quand.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if pos:
        champs.update({"lat": {"doubleValue": pos[0]}, "lng": {"doubleValue": pos[1]},
                       "gps": {"booleanValue": True}, "manual": {"booleanValue": False},
                       "locationSource": {"stringValue": "media-gps"}})
    masque = "&".join(f"updateMask.fieldPaths={k}" for k in champs)
    url = (f"https://firestore.googleapis.com/v1/projects/{project}/databases/"
           f"(default)/documents/photos/{doc_id}?{masque}")
    req = urllib.request.Request(url, data=json.dumps({"fields": champs}).encode(),
                                 method="PATCH",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=30).read()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--commit", action="store_true", help="ecrire (sinon simple apercu)")
    args = ap.parse_args()

    project, key = firebase_config()
    photos = []
    for doc in fs_list(project, key, "photos"):
        f = fields(doc)
        url = str(f.get("url") or "")
        if f.get("type") != "video" and "/image/upload/" in url \
                and url.lower().endswith((".jpg", ".jpeg")):
            photos.append((doc["name"].rsplit("/", 1)[-1], f))
    print(f"{len(photos)} photos JPEG a examiner", flush=True)

    corrections, sans_exif = [], 0
    for n, (doc_id, f) in enumerate(photos, 1):
        if n % 100 == 0:
            print(f"  ... {n}/{len(photos)}", flush=True)
        try:
            brut, dec, pos = exif_dates(f["url"])
            local = datetime.datetime.strptime(brut, "%Y:%m:%d %H:%M:%S")
        except Exception:
            sans_exif += 1
            continue
        jour = local.strftime("%Y-%m-%d")
        declaree = dt_utc(f.get("capturedAt")) or dt_utc(f.get("at"))
        if dec:
            sgn = -1 if dec[0] == "-" else 1
            vraie = local.replace(tzinfo=UTC) - sgn * datetime.timedelta(
                hours=int(dec[1:3]), minutes=int(dec[4:6]))
        else:
            vraie = local.replace(tzinfo=UTC)
        ecart_h = abs((vraie - declaree).total_seconds()) / 3600 if declaree else 1e9
        refaire_instant = ecart_h > (0.02 if dec else MARGE_H)
        bouger = None
        if pos:
            try:
                dla, dlo = float(f.get("lat")), float(f.get("lng"))
                km = (((pos[0] - dla) * 111) ** 2 + ((pos[1] - dlo) * 111) ** 2) ** .5
            except (TypeError, ValueError):
                km = 1e9
            if km > 0.05 or f.get("locationSource") != "media-gps":
                bouger = (pos, km)
        if not refaire_instant and f.get("date") == jour and not bouger:
            continue
        corrections.append((doc_id, f.get("displayName") or f.get("name"),
                            f.get("date"), declaree, jour,
                            vraie if refaire_instant else None, bouger))

    print(f"\n  {sans_exif} sans EXIF lisible (ignorees), {len(corrections)} a corriger :\n")
    for _, qui, d0, declaree, jour, vraie, bouger in corrections:
        quoi = (f"instant {declaree:%d/%m %H:%M}Z -> {vraie:%d/%m %H:%M}Z" if vraie
                else ("" if d0 == jour else "jour seulement (fuseau)"))
        ou = f"position deplacee de {bouger[1]:.1f} km -> GPS EXIF" if bouger else ""
        print(f"    {qui:8}  jour {d0} -> {jour}   {quoi}  {ou}")

    if not args.commit:
        print("\n[APERCU] Rien ecrit. Relancer avec --commit pour appliquer.")
        return
    token = jeton()
    faits = 0
    for doc_id, qui, _, _, jour, vraie, bouger in corrections:
        try:
            ecrire(token, project, doc_id, jour, vraie, bouger and bouger[0])
            faits += 1
        except urllib.error.HTTPError as e:
            print(f"  echec sur {qui} ({doc_id}) : {e.code} {e.reason} {e.read()[:200]!r}")
    print(f"\n{faits}/{len(corrections)} photos redatees.")


if __name__ == "__main__":
    main()
