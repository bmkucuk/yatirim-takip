# -*- coding: utf-8 -*-
"""Teknik Analiz sekmesi.

Sinyaller Claude tarafından üretilir (elle değerlendirme + zamanlanmış taramalar)
ve /teknik/api/* uçlarıyla buraya yazılır. Bu modül hesap yapmaz; kaydeder,
gösterir ve sinyal sonrası 1/5/10 işlem günü getirisini otomatik doldurur.
"""
import os, json
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Blueprint, render_template, request, jsonify, abort, session

try:
    import markdown as _md
except ImportError:  # paket yoksa düz metin
    _md = None

TR = ZoneInfo("Europe/Istanbul")
DOKUMAN_URL = "https://claude.ai/artifact/DM8sYyciDUm53wyunpfKMh"
GRUPLAR = [("TR", "Türkiye"), ("ABD", "ABD pozisyonlar"), ("TAKIP", "Takipte, pozisyonda değil")]
SINYALLER = ("AL", "TUT", "SAT")

bp = Blueprint("teknik", __name__, url_prefix="/teknik")
_ctx = {}


def simdi():
    return datetime.now(TR).strftime("%Y-%m-%d %H:%M")


def api_key_ok():
    beklenen = os.environ.get("TEKNIK_API_KEY") or os.environ.get("CRON_KEY", "")
    gelen = request.headers.get("X-API-Key") or request.args.get("key", "")
    return bool(beklenen) and gelen == beklenen


def md(metin):
    if not metin:
        return ""
    if _md:
        return _md.markdown(metin, extensions=["tables", "sane_lists", "nl2br"])
    from markupsafe import escape
    return str(escape(metin)).replace("\n", "<br>")


def sinyal_kok(s):
    """'🟡 TUT (SAT'a yakın)' → 'TUT'"""
    s = (s or "").upper()
    for k in SINYALLER:
        if k in s:
            return k
    return ""


def tablolari_kur(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS ta_kagit (
        kod TEXT PRIMARY KEY, ad TEXT, tv TEXT, grup TEXT DEFAULT 'TAKIP', sira INTEGER DEFAULT 0,
        poz_semboller TEXT DEFAULT '', fiyat TEXT DEFAULT '', son_sinyal TEXT DEFAULT '',
        onceki_sinyal TEXT DEFAULT '', son_deg TEXT DEFAULT '', kritik TEXT DEFAULT '',
        uzman TEXT DEFAULT '', guncelleme TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS ta_sinyal (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kod TEXT, zaman TEXT, sinyal TEXT, onceki TEXT,
        fiyat REAL, gerekce TEXT, kaynak TEXT DEFAULT 'otomatik', g1 REAL, g5 REAL, g10 REAL);
    CREATE TABLE IF NOT EXISTS ta_degerlendirme (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kod TEXT, zaman TEXT, baslik TEXT, metin TEXT, sinyal TEXT);
    CREATE TABLE IF NOT EXISTS ta_uzman (
        id INTEGER PRIMARY KEY AUTOINCREMENT, tarih TEXT, baslik TEXT, link TEXT, ozet TEXT);
    CREATE TABLE IF NOT EXISTS ta_tarama (
        kod TEXT PRIMARY KEY, fiyat REAL, st2 INTEGER, st2_cizgi REAL, st4 INTEGER, st4_cizgi REAL,
        stG INTEGER, wt1 REAL, wt2 REAL, ema200 REAL, bulut_ust REAL, hacim_oran REAL, zaman TEXT);
    CREATE TABLE IF NOT EXISTS ta_fiyat (kod TEXT, tarih TEXT, fiyat REAL, PRIMARY KEY (kod, tarih));
    CREATE TABLE IF NOT EXISTS ta_metin (anahtar TEXT PRIMARY KEY, baslik TEXT, metin TEXT, zaman TEXT);
    CREATE TABLE IF NOT EXISTS ta_bildirim (
        id INTEGER PRIMARY KEY AUTOINCREMENT, zaman TEXT, baslik TEXT, mesaj TEXT);
    """)


# ---------------- getiri / isabet ----------------
def getirileri_doldur(conn, kod):
    """Sinyal fiyatından sonraki 1., 5. ve 10. işlem günü kapanışına göre % değişim."""
    gunler = [r["tarih"] for r in conn.execute(
        "SELECT tarih FROM ta_fiyat WHERE kod=? ORDER BY tarih", (kod,)).fetchall()]
    if not gunler:
        return
    fiyatlar = {r["tarih"]: r["fiyat"] for r in conn.execute(
        "SELECT tarih, fiyat FROM ta_fiyat WHERE kod=?", (kod,)).fetchall()}
    for s in conn.execute("SELECT * FROM ta_sinyal WHERE kod=? AND (g1 IS NULL OR g5 IS NULL OR g10 IS NULL)"
                          " AND fiyat IS NOT NULL", (kod,)).fetchall():
        sonra = [g for g in gunler if g > s["zaman"][:10]]
        guncel = {}
        for n, alan in ((1, "g1"), (5, "g5"), (10, "g10")):
            if s[alan] is None and len(sonra) >= n:
                guncel[alan] = round((fiyatlar[sonra[n - 1]] / s["fiyat"] - 1) * 100, 2)
        if guncel:
            conn.execute(f"UPDATE ta_sinyal SET {', '.join(k + '=?' for k in guncel)} WHERE id=?",
                         (*guncel.values(), s["id"]))


def isabet_ozeti(satirlar):
    """AL sonrası yükseliş / SAT sonrası düşüş = isabet. TUT sayılmaz."""
    sonuc = {}
    for alan in ("g1", "g5", "g10"):
        top = dog = 0
        for r in satirlar:
            k, v = sinyal_kok(r["sinyal"]), r[alan]
            if v is None or k not in ("AL", "SAT"):
                continue
            top += 1
            dog += 1 if (k == "AL" and v > 0) or (k == "SAT" and v < 0) else 0
        sonuc[alan] = (dog, top, round(dog / top * 100) if top else None)
    return sonuc


# ---------------- pozisyon eşlemesi ----------------
def pozisyon_haritasi(user_id):
    try:
        portfoy = _ctx["hesapla_portfoy"](user_id)
    except Exception:
        return {}
    return {p["sembol"].upper(): p for p in portfoy}


def kagit_pozisyonlari(k, harita):
    out = []
    for s in [x.strip().upper() for x in (k["poz_semboller"] or "").split(",") if x.strip()]:
        if s in harita:
            out.append(harita[s])
    return out


# ---------------- sayfalar ----------------
@bp.route("/")
def kagitlar():
    with _ctx["get_db"]() as conn:
        rows = conn.execute("SELECT * FROM ta_kagit ORDER BY sira, kod").fetchall()
        tarama = {r["kod"]: r for r in conn.execute("SELECT * FROM ta_tarama").fetchall()}
        son_sz = {r[0]: r[1] for r in conn.execute("SELECT kod, MAX(zaman) FROM ta_sinyal GROUP BY kod").fetchall()}
        esik = (datetime.now(TR) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
        degisen = [r for r in conn.execute("SELECT * FROM ta_sinyal WHERE zaman >= ? ORDER BY zaman DESC, id DESC",
                                           (esik,)).fetchall()
                   if r["onceki"] and r["kaynak"] != "yeniden başlatma"
                   and sinyal_kok(r["onceki"]) != sinyal_kok(r["sinyal"])]
        esik2 = (datetime.now(TR) - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M")
        bildirimler = conn.execute("SELECT * FROM ta_bildirim WHERE zaman >= ? ORDER BY id DESC LIMIT 20",
                                   (esik2,)).fetchall()
    if "XAUUSD" in tarama and "ALTIN.S1" not in tarama:
        tarama["ALTIN.S1"] = tarama["XAUUSD"]
    harita = pozisyon_haritasi(session["user_id"])
    gruplar = []
    for g, ad in GRUPLAR:
        satirlar = [{"k": r, "poz": kagit_pozisyonlari(r, harita), "t": tarama.get(r["kod"]),
                     "yeni": bool(tarama.get(r["kod"]) and (tarama[r["kod"]]["zaman"] or "") > (son_sz.get(r["kod"]) or ""))}
                    for r in rows if r["grup"] == g]
        if satirlar:
            gruplar.append((ad, satirlar))
    return render_template("teknik/kagitlar.html", gruplar=gruplar, sinyal_kok=sinyal_kok,
                           dokuman=DOKUMAN_URL, tr_fiyat=tr_fiyat, tr_zaman=tr_zaman,
                           degisen=degisen, bildirimler=bildirimler, yeni_kodlar={r["kod"] for r in degisen})


AYLAR = ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]


def tr_fiyat(x):
    if x is None:
        return "—"
    s = f"{x:,.0f}" if abs(x) >= 10000 else f"{x:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def tr_zaman(z):
    try:
        return f"{int(z[8:10])} {AYLAR[int(z[5:7]) - 1]} {z[11:16]}"
    except Exception:
        return z or ""


@bp.route("/k/<kod>")
def kagit(kod):
    kod = kod.upper()
    with _ctx["get_db"]() as conn:
        k = conn.execute("SELECT * FROM ta_kagit WHERE kod=?", (kod,)).fetchone()
        if not k:
            abort(404)
        degs = conn.execute("SELECT * FROM ta_degerlendirme WHERE kod=? ORDER BY zaman DESC, id DESC",
                            (kod,)).fetchall()
        sinyaller = conn.execute("SELECT * FROM ta_sinyal WHERE kod=? ORDER BY zaman DESC, id DESC",
                                 (kod,)).fetchall()
        t = conn.execute("SELECT * FROM ta_tarama WHERE kod=?", (kod,)).fetchone()
    poz = kagit_pozisyonlari(k, pozisyon_haritasi(session["user_id"]))
    return render_template("teknik/kagit.html", k=k, degs=degs, sinyaller=sinyaller, t=t, poz=poz,
                           md=md, sinyal_kok=sinyal_kok, isabet=isabet_ozeti(sinyaller),
                           dokuman=DOKUMAN_URL, tr_fiyat=tr_fiyat, tr_zaman=tr_zaman)


@bp.route("/sinyaller")
def sinyaller():
    with _ctx["get_db"]() as conn:
        rows = conn.execute("SELECT * FROM ta_sinyal ORDER BY zaman DESC, id DESC").fetchall()
    kodlar = sorted({r["kod"] for r in rows})
    kagit_isabet = [(kd, isabet_ozeti([r for r in rows if r["kod"] == kd])) for kd in kodlar]
    return render_template("teknik/sinyaller.html", rows=rows, genel=isabet_ozeti(rows),
                           kagit_isabet=kagit_isabet, sinyal_kok=sinyal_kok)


@bp.route("/uzman")
def uzman():
    with _ctx["get_db"]() as conn:
        rows = conn.execute("SELECT * FROM ta_uzman ORDER BY tarih DESC, id DESC").fetchall()
    return render_template("teknik/uzman.html", rows=rows, md=md)


@bp.route("/sayfa/<anahtar>")
def metin_sayfasi(anahtar):
    with _ctx["get_db"]() as conn:
        r = conn.execute("SELECT * FROM ta_metin WHERE anahtar=?", (anahtar,)).fetchone()
    if not r:
        abort(404)
    return render_template("teknik/metin.html", r=r, md=md)


@bp.route("/tarama")
def tarama():
    with _ctx["get_db"]() as conn:
        rows = conn.execute("SELECT t.*, k.sira, k.ad FROM ta_tarama t LEFT JOIN ta_kagit k ON k.kod=t.kod"
                            " ORDER BY k.sira, t.kod").fetchall()
    son = max((r["zaman"] for r in rows if r["zaman"]), default=None)
    return render_template("teknik/tarama.html", rows=rows, son=tr_zaman(son) if son else None)


# ---------------- API (Claude yazar) ----------------
def _api():
    if not api_key_ok():
        abort(403)
    return request.get_json(force=True, silent=True) or {}


KAGIT_ALANLARI = ("ad", "tv", "grup", "sira", "poz_semboller", "fiyat", "son_sinyal", "onceki_sinyal",
                  "son_deg", "kritik", "uzman")


def kagit_yaz(conn, kod, veri):
    kod = kod.upper()
    if not conn.execute("SELECT 1 FROM ta_kagit WHERE kod=?", (kod,)).fetchone():
        conn.execute("INSERT INTO ta_kagit (kod) VALUES (?)", (kod,))
    alanlar = {k: veri[k] for k in KAGIT_ALANLARI if k in veri}
    alanlar["guncelleme"] = simdi()
    conn.execute(f"UPDATE ta_kagit SET {', '.join(k + '=?' for k in alanlar)} WHERE kod=?",
                 (*alanlar.values(), kod))


@bp.route("/api/kagit/<kod>", methods=["POST"])
def api_kagit(kod):
    veri = _api()
    with _ctx["get_db"]() as conn:
        kagit_yaz(conn, kod, veri)
    return jsonify(ok=True)


@bp.route("/api/kagit/<kod>/sil", methods=["POST"])
def api_kagit_sil(kod):
    _api()
    with _ctx["get_db"]() as conn:
        conn.execute("DELETE FROM ta_kagit WHERE kod=?", (kod.upper(),))
        conn.execute("DELETE FROM ta_tarama WHERE kod=?", (kod.upper(),))
    return jsonify(ok=True)


@bp.route("/api/sinyal", methods=["POST"])
def api_sinyal():
    """Yeni sinyal: geçmişe yazar, kağıdın Önceki/Son sinyalini günceller.
    {kod, sinyal, fiyat, gerekce, zaman?, kaynak?, kritik?, son_deg?, fiyat_metin?, guncelle_kagit?}"""
    v = _api()
    kod = v["kod"].upper()
    zaman = v.get("zaman") or simdi()
    with _ctx["get_db"]() as conn:
        k = conn.execute("SELECT * FROM ta_kagit WHERE kod=?", (kod,)).fetchone()
        eski = k["son_sinyal"] if k else ""
        conn.execute("INSERT INTO ta_sinyal (kod, zaman, sinyal, onceki, fiyat, gerekce, kaynak)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (kod, zaman, v["sinyal"], eski, v.get("fiyat"), v.get("gerekce", ""),
                      v.get("kaynak", "otomatik")))
        if v.get("guncelle_kagit", True):
            yeni = {"son_sinyal": v["sinyal"]}
            if eski and sinyal_kok(eski) != sinyal_kok(v["sinyal"]):
                yeni["onceki_sinyal"] = f"{eski} → {v['sinyal']} ({zaman[8:10]}.{zaman[5:7]} {zaman[11:16]})"
            for a in ("kritik", "son_deg"):
                if v.get(a):
                    yeni[a] = v[a]
            if v.get("fiyat_metin"):
                yeni["fiyat"] = v["fiyat_metin"]
            kagit_yaz(conn, kod, yeni)
    return jsonify(ok=True)


@bp.route("/api/degerlendirme", methods=["POST"])
def api_degerlendirme():
    """{kod, baslik, metin (markdown), sinyal?, zaman?}"""
    v = _api()
    with _ctx["get_db"]() as conn:
        conn.execute("INSERT INTO ta_degerlendirme (kod, zaman, baslik, metin, sinyal) VALUES (?,?,?,?,?)",
                     (v["kod"].upper(), v.get("zaman") or simdi(), v.get("baslik", ""), v.get("metin", ""),
                      v.get("sinyal", "")))
    return jsonify(ok=True)


@bp.route("/api/uzman", methods=["POST"])
def api_uzman():
    """{tarih, baslik, link?, ozet (markdown)}"""
    v = _api()
    with _ctx["get_db"]() as conn:
        conn.execute("INSERT INTO ta_uzman (tarih, baslik, link, ozet) VALUES (?,?,?,?)",
                     (v.get("tarih") or simdi()[:10], v.get("baslik", ""), v.get("link", ""), v.get("ozet", "")))
    return jsonify(ok=True)


@bp.route("/api/tarama", methods=["POST"])
def api_tarama():
    """[{kod, fiyat, st2, st2_cizgi, st4, st4_cizgi, stG, wt1, wt2, ema200, bulut_ust, hacim_oran}]
    Önceki durumu döndürür; günlük kapanış fiyatını saklar ve sinyal getirilerini doldurur."""
    liste = _api()
    if isinstance(liste, dict):
        liste = liste.get("liste", [])
    alanlar = ("fiyat", "st2", "st2_cizgi", "st4", "st4_cizgi", "stG", "wt1", "wt2", "ema200",
               "bulut_ust", "hacim_oran")
    zaman = simdi()
    onceki = {}
    with _ctx["get_db"]() as conn:
        for v in liste:
            kod = v["kod"].upper()
            r = conn.execute("SELECT * FROM ta_tarama WHERE kod=?", (kod,)).fetchone()
            onceki[kod] = dict(r) if r else None
            deg = [v.get(a) for a in alanlar]
            conn.execute(f"INSERT OR REPLACE INTO ta_tarama (kod, {', '.join(alanlar)}, zaman)"
                         f" VALUES (?, {', '.join('?' for _ in alanlar)}, ?)", (kod, *deg, zaman))
            if v.get("fiyat") is not None:
                conn.execute("INSERT OR REPLACE INTO ta_fiyat (kod, tarih, fiyat) VALUES (?,?,?)",
                             (kod, v.get("tarih") or zaman[:10], v["fiyat"]))
                # Kağıt kartındaki fiyat her taramada güncel kalsın (sinyal değişmese de)
                conn.execute("UPDATE ta_kagit SET fiyat=? WHERE kod=?",
                             (tr_fiyat(float(v["fiyat"])), kod))
            getirileri_doldur(conn, kod)
    return jsonify(ok=True, onceki=onceki)


@bp.route("/api/fiyat", methods=["POST"])
def api_fiyat():
    """Yalnızca fiyat günceller (ör. ABD kapanışı): [{kod, fiyat, tarih?}].
    Gösterge değerlerine dokunmaz."""
    liste = _api()
    if isinstance(liste, dict):
        liste = liste.get("liste", [])
    zaman = simdi()
    with _ctx["get_db"]() as conn:
        for v in liste:
            kod = v["kod"].upper()
            f = float(v["fiyat"])
            if conn.execute("SELECT 1 FROM ta_tarama WHERE kod=?", (kod,)).fetchone():
                conn.execute("UPDATE ta_tarama SET fiyat=?, zaman=? WHERE kod=?", (f, zaman, kod))
            else:
                conn.execute("INSERT INTO ta_tarama (kod, fiyat, zaman) VALUES (?,?,?)", (kod, f, zaman))
            conn.execute("INSERT OR REPLACE INTO ta_fiyat (kod, tarih, fiyat) VALUES (?,?,?)",
                         (kod, v.get("tarih") or zaman[:10], f))
            conn.execute("UPDATE ta_kagit SET fiyat=? WHERE kod=?", (tr_fiyat(f), kod))
            getirileri_doldur(conn, kod)
    return jsonify(ok=True, adet=len(liste))


@bp.route("/api/metin/<anahtar>", methods=["POST"])
def api_metin(anahtar):
    """{baslik, metin (markdown)} — ör. 'gecmis-test'"""
    v = _api()
    with _ctx["get_db"]() as conn:
        conn.execute("INSERT OR REPLACE INTO ta_metin (anahtar, baslik, metin, zaman) VALUES (?,?,?,?)",
                     (anahtar, v.get("baslik", anahtar), v.get("metin", ""), simdi()))
    return jsonify(ok=True)


@bp.route("/api/metin/<anahtar>", methods=["GET"])
def api_metin_oku(anahtar):
    if not api_key_ok():
        abort(403)
    with _ctx["get_db"]() as conn:
        r = conn.execute("SELECT * FROM ta_metin WHERE anahtar=?", (anahtar,)).fetchone()
    return jsonify(dict(r) if r else {})


@bp.route("/api/durum")
def api_durum():
    if not api_key_ok():
        abort(403)
    with _ctx["get_db"]() as conn:
        k = [dict(r) for r in conn.execute("SELECT * FROM ta_kagit ORDER BY sira").fetchall()]
        t = [dict(r) for r in conn.execute("SELECT * FROM ta_tarama").fetchall()]
    return jsonify(kagitlar=k, tarama=t)


def kur(app, get_db, login_required, hesapla_portfoy):
    _ctx.update(get_db=get_db, hesapla_portfoy=hesapla_portfoy)

    # API uçları anahtarla, sayfalar oturumla korunur
    @bp.before_request
    def _koru():
        if request.endpoint and ".api_" not in request.endpoint:
            if "user_id" not in session:
                from flask import redirect, url_for
                return redirect(url_for("login", next=request.full_path))

    with get_db() as conn:
        tablolari_kur(conn)
    app.register_blueprint(bp)


@bp.route("/api/bildirim", methods=["POST"])
def api_bildirim():
    """{mesaj, baslik?} — ntfy ile telefona bildirim. Konu ta_metin 'ntfy-konu' kaydında."""
    v = _api()
    with _ctx["get_db"]() as conn:
        r = conn.execute("SELECT metin FROM ta_metin WHERE anahtar='ntfy-konu'").fetchone()
    konu = (r["metin"].strip() if r else "") or os.environ.get("NTFY_TOPIC", "")
    if not konu:
        return jsonify(ok=False, hata="ntfy konusu tanımlı değil"), 400
    govde = {"topic": konu, "title": v.get("baslik") or "Sinyal değişikliği",
             "message": v.get("mesaj", ""), "tags": ["chart_with_upwards_trend"],
             "click": "https://yatirim-takip-murat.fly.dev/teknik/"}
    with _ctx["get_db"]() as conn:
        cur = conn.execute("INSERT INTO ta_bildirim (zaman, baslik, mesaj) VALUES (?,?,?)",
                           (v.get("zaman") or datetime.now(TR).strftime("%Y-%m-%d %H:%M"), govde["title"], govde["message"]))
        bid = cur.lastrowid
        conn.commit()
    govde["click"] = f"https://yatirim-takip-murat.fly.dev/teknik/#b{bid}"
    if v.get("sadece_kayit"):
        return jsonify(ok=True, id=bid)
    try:
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(govde).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        return jsonify(ok=False, hata=str(e)), 502
    return jsonify(ok=True)


@bp.route("/api/pozisyonlar")
def api_pozisyonlar():
    """Yatırım Takip'teki güncel pozisyonlar (anahtarla; kullanıcı ?user=, varsayılan 1)."""
    if not api_key_ok():
        abort(403)
    uid = int(request.args.get("user", 1))
    alanlar = ("sembol", "tur", "para_birimi", "kalan_adet", "alis_maliyet", "son_fiyat", "mevcut_deger",
               "kar_zarar", "kar_zarar_yuzde", "ort_maliyet")
    out = []
    for p in pozisyon_haritasi(uid).values():
        out.append({k: p[k] for k in p.keys() if k in alanlar} if hasattr(p, "keys") else p)
    return jsonify(out)
