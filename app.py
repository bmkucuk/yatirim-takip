# -*- coding: utf-8 -*-
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash, make_response
from functools import wraps
import sqlite3, os, hashlib, secrets, re, json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from price_fetcher import fetch_all_prices, fetch_fon_icerik_fiyatlari, fon_getiri_hesapla, fetch_piyasa_verileri, fetch_milliyet_altin, fetch_milliyet_fiyatlar, fetch_altin_s1_milliyet, fetch_altin_s1_doviz, fetch_altin_s1, fetch_fon_aralik
import kap_client
try:
    import anthropic
except ImportError:
    anthropic = None

app = Flask(__name__)
from datetime import timedelta as _td
app.config["PERMANENT_SESSION_LIFETIME"] = _td(days=90)
app.json.sort_keys = False  # tojson/jsonify sözlük sırasını korusun (Fon İçerik kart sıralaması buna dayanıyor)
app.jinja_env.policies["json.dumps_kwargs"] = {"sort_keys": False}  # Jinja'nın |tojson filtresi ayrıca sort_keys=True zorluyor, onu da kapat
app.secret_key = os.environ.get("SECRET_KEY", secrets.token_hex(32))

DB_PATH = os.environ.get("DB_PATH", "/data/yatirim.db")

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
ASISTAN_MODEL = "claude-sonnet-5"
asistan_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if (anthropic and ANTHROPIC_API_KEY) else None

def get_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    with get_db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            email TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS hesaplar (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ad TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS aracilar (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ad TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS islemler (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            sembol TEXT NOT NULL,
            tur TEXT NOT NULL,
            hesap TEXT,
            araciKurum TEXT,
            alissat TEXT NOT NULL,
            adet REAL NOT NULL,
            fiyat REAL NOT NULL,
            tutar REAL NOT NULL,
            tarih TEXT NOT NULL,
            para_birimi TEXT DEFAULT 'TRY',
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS fiyat_gecmisi (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sembol TEXT NOT NULL,
            tarih TEXT NOT NULL,
            fiyat REAL NOT NULL,
            UNIQUE(sembol, tarih)
        );
        CREATE TABLE IF NOT EXISTS price_fetch_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tarih TEXT,
            sonuc TEXT,
            detay TEXT
        );
        CREATE TABLE IF NOT EXISTS semboller (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kod TEXT NOT NULL,
            ad TEXT,
            tur TEXT NOT NULL,
            piyasa TEXT NOT NULL,
            UNIQUE(kod, piyasa)
        );
        CREATE TABLE IF NOT EXISTS kiyaslama_global_tarih (
            user_id INTEGER PRIMARY KEY,
            ilk_tarih TEXT NOT NULL DEFAULT '',
            son_tarih TEXT NOT NULL DEFAULT '',
            toplam_para REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS nakit_bakiye (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            para_birimi TEXT NOT NULL,
            araciKurum TEXT NOT NULL DEFAULT '',
            tutar REAL NOT NULL DEFAULT 0,
            UNIQUE(user_id, para_birimi, araciKurum)
        );
        CREATE TABLE IF NOT EXISTS kiyaslama_portfoy (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ad TEXT NOT NULL,
            ilk_tarih TEXT NOT NULL,
            son_tarih TEXT NOT NULL,
            toplam_para REAL NOT NULL,
            sira INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS kiyaslama_kalem (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            portfoy_id INTEGER NOT NULL,
            sembol TEXT NOT NULL,
            agirlik REAL NOT NULL,
            ilk_fiyat REAL,
            son_fiyat REAL,
            vergi_orani REAL DEFAULT 0,
            FOREIGN KEY(portfoy_id) REFERENCES kiyaslama_portfoy(id)
        );
        CREATE TABLE IF NOT EXISTS fon_kompozisyon (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fon_kod TEXT NOT NULL,
            fon_ad TEXT,
            hisse_kod TEXT NOT NULL,
            agirlik REAL NOT NULL,
            donem TEXT,
            guncelleme_tarihi TEXT DEFAULT (datetime('now')),
            UNIQUE(fon_kod, hisse_kod)
        );
        CREATE TABLE IF NOT EXISTS fon_silinen (
            fon_kod TEXT PRIMARY KEY,
            silinme_tarihi TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS fon_bilgi (
            fon_kod TEXT PRIMARY KEY,
            alis_valoru TEXT,
            satis_valoru TEXT,
            risk_degeri TEXT,
            guncelleme_tarihi TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS fon_getiri_cache (
            fon_kod TEXT PRIMARY KEY,
            son_fiyat REAL,
            getiri_hafta REAL,
            getiri_1ay REAL,
            getiri_3ay REAL,
            getiri_6ay REAL,
            getiri_1yil REAL,
            getiri_yilbasi REAL,
            guncelleme_tarihi TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS piyasa_kart_sira (
            user_id INTEGER NOT NULL,
            kart_kod TEXT NOT NULL,
            sira INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, kart_kod)
        );
        CREATE TABLE IF NOT EXISTS fon_icerik_adet (
            user_id INTEGER NOT NULL,
            fon_kod TEXT NOT NULL,
            adet REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, fon_kod)
        );
        CREATE TABLE IF NOT EXISTS fon_vergi_durumu (
            fon_kod TEXT PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS fiyat_takip_ekstra (
            user_id INTEGER NOT NULL,
            sembol TEXT NOT NULL,
            tur TEXT NOT NULL,
            PRIMARY KEY (user_id, sembol)
        );
        CREATE TABLE IF NOT EXISTS fiyat_takip_gizli (
            user_id INTEGER NOT NULL,
            sembol TEXT NOT NULL,
            PRIMARY KEY (user_id, sembol)
        );
        """)
    # İlk kurulumda vergisiz fon listesini varsayılan setle doldur (tablo boşsa).
    with get_db() as conn:
        bos_mu = conn.execute("SELECT COUNT(*) as c FROM fon_vergi_durumu").fetchone()["c"] == 0
        if bos_mu:
            for kod in VERGISIZ_FONLAR_VARSAYILAN:
                conn.execute("INSERT OR IGNORE INTO fon_vergi_durumu (fon_kod) VALUES (?)", (kod,))
    try:
        conn.execute("ALTER TABLE fon_bilgi ADD COLUMN sira INTEGER")
    except Exception:
        pass
    # Migration: mevcut tablolara eksik kolonları ekle
    try:
        conn.execute("ALTER TABLE kiyaslama_kalem ADD COLUMN vergi_orani REAL DEFAULT 0")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE kiyaslama_kalem ADD COLUMN sira INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE kiyaslama_global_tarih ADD COLUMN toplam_para REAL DEFAULT 0")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE fon_getiri_cache ADD COLUMN getiri_hafta REAL")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE fon_getiri_cache ADD COLUMN getiri_yilbasi REAL")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE islemler ADD COLUMN komisyon REAL DEFAULT 0")
    except Exception:
        pass
    # nakit_bakiye: aracı kurum bazına geçiş (eski kayıtlar Midas'a atanır)
    _cols = [r[1] for r in conn.execute("PRAGMA table_info(nakit_bakiye)").fetchall()]
    if "araciKurum" not in _cols:
        conn.execute("ALTER TABLE nakit_bakiye RENAME TO nakit_bakiye_eski")
        conn.execute("""CREATE TABLE nakit_bakiye (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            para_birimi TEXT NOT NULL,
            araciKurum TEXT NOT NULL DEFAULT '',
            tutar REAL NOT NULL DEFAULT 0,
            UNIQUE(user_id, para_birimi, araciKurum))""")
        conn.execute("""INSERT INTO nakit_bakiye (id,user_id,para_birimi,araciKurum,tutar)
                        SELECT id,user_id,para_birimi,'Midas',tutar FROM nakit_bakiye_eski""")
        conn.execute("DROP TABLE nakit_bakiye_eski")
    _tek_seferlik_smh_islemi(conn)
    _tek_seferlik_smh_komisyon(conn)
    _tek_seferlik_smh_tutar(conn)
    _tek_seferlik_abd_komisyon_geriye_donuk(conn)
    _tek_seferlik_smh_2_adet_2026_10_30(conn)
    _tek_seferlik_smh_3_adet_2026_11_11(conn)
    _tek_seferlik_bist_2026_11_12(conn)
    _tek_seferlik_dly_2026_11_12(conn)
    _tek_seferlik_nakit_2026_11_12(conn)
    _tek_seferlik_zpx30_satis_2026_11_12(conn)
    _tek_seferlik_midas_nakit_2026_11_12b(conn)
    _tek_seferlik_dly_gecmis_fiyat_2026_11_13(conn)
    _tek_seferlik_dly_alis_2026_11_13(conn)
    _tek_seferlik_dly_alis_fiyat_duzelt_2026_11_13(conn)
    _tek_seferlik_altin_s1_2026_11_23(conn)
    _tek_seferlik_smh_5_adet_2026_12_01(conn)
    _tek_seferlik_igv_5_adet_2026_12_01(conn)
    _tek_seferlik_spy_5_adet_2026_12_01(conn)
    _tek_seferlik_aapl_satis_2_adet_2026_12_01(conn)
    _tek_seferlik_qqqm_5_adet_2026_12_02(conn)
    _tek_seferlik_smh_5_adet_2026_12_03(conn)
    _tek_seferlik_dram_10_adet_2026_12_03(conn)
    _tek_seferlik_igv_5_adet_2026_12_03(conn)
    _tek_seferlik_altin_s1_1000_2026_12_17(conn)
    _tek_seferlik_altin_s1_1000_2026_12_18(conn)
    conn.commit()


ABD_ISLEM_KOMISYONU = 1.5  # USD, alış ve satışta sabit

def _komisyon_hesapla(tur):
    """Borsa USA işlemlerinde her alış/satışta sabit $1,50 komisyon; diğerlerinde 0."""
    return ABD_ISLEM_KOMISYONU if tur == "ABD" else 0.0


def _tek_seferlik_abd_komisyon_geriye_donuk(conn):
    """Mevcut tüm Borsa USA işlemlerine $1,50 komisyonu uygular (maliyet ve tutar güncellenir)."""
    anahtar = "abd_komisyon_geriye_donuk_1_5"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    conn.execute("""
        UPDATE islemler SET komisyon=?,
            tutar = CASE WHEN alissat='Alış' THEN adet*fiyat + ? ELSE adet*fiyat - ? END
        WHERE tur='ABD' AND (komisyon IS NULL OR komisyon=0)
    """, (ABD_ISLEM_KOMISYONU, ABD_ISLEM_KOMISYONU, ABD_ISLEM_KOMISYONU))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_smh_2_adet_2026_10_30(conn):
    """30.10.2026 SMH limit alış: 2 adet x $532,14 + $1,50 komisyon (tek seferlik)."""
    anahtar = "smh_alis_2_adet_2026_10_30"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 2.0, 532.14, "2026-10-30", ABD_ISLEM_KOMISYONU
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "SMH", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("SMH", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_smh_3_adet_2026_11_11(conn):
    """11.11.2026 SMH alış: 3 adet x $513,50 + $1,50 komisyon (tek seferlik)."""
    anahtar = "smh_alis_3_adet_2026_11_11"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 3.0, 513.50, "2026-11-11", ABD_ISLEM_KOMISYONU
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "SMH", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("SMH", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_bist_2026_11_12(conn):
    """12.11.2026 bildirilen BIST işlemleri (tek seferlik):
    ZPX30 1.000 adet x 191,50 (5 Kas), ALTIN.S1 1.000 adet x 70,80 (4 Kas), ALTIN.S1 1.000 adet x 71,80 (10 Kas)."""
    anahtar = "bist_2026_11_12_uc_islem"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap FROM islemler WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    hesap = (son["hesap"] if son else "") or ""
    islemler_listesi = [
        ("ZPX30", "2026-11-05", 1000.0, 191.50),
        ("ALTIN.S1", "2026-11-04", 1000.0, 70.80),
        ("ALTIN.S1", "2026-11-10", 1000.0, 71.80),
    ]
    for sembol, tarih, adet, fiyat in islemler_listesi:
        conn.execute("""
            INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (uid, sembol, "BIST", hesap, "Midas", "Alış", adet, fiyat,
              _islem_tutari(adet, fiyat, "Alış", 0.0), tarih, 0.0))
        conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                     (sembol, tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_dly_2026_11_12(conn):
    """DLY (Deniz Portföy Para Piyasası (TL) Fonu) DenizBank işlemleri, hesap Murat (tek seferlik)."""
    anahtar = "dly_denizbank_6_islem_2026_11_12"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    liste = [
        ("2026-10-09", "Alış", 219710.0, 6.372033),
        ("2026-10-21", "Satış", 31028.0, 6.445962),
        ("2026-10-22", "Alış", 30996.0, 6.45227),
        ("2026-11-04", "Satış", 109839.0, 6.530329),
        ("2026-11-06", "Alış", 5643.0, 6.544201),
        ("2026-11-06", "Alış", 191008.0, 6.544201),
    ]
    for tarih, alissat, adet, fiyat in liste:
        conn.execute("""
            INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (uid, "DLY", "FON", "Murat", "DenizBank", alissat, adet, fiyat,
              _islem_tutari(adet, fiyat, alissat, 0.0), tarih, 0.0))
        conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                     ("DLY", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_nakit_2026_11_12(conn):
    """Midas yatırım hesabı nakit bakiyeleri (12.11.2026): TL 369.236,03 ve USD 15.609,82."""
    anahtar = "nakit_midas_2026_11_12"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    for pb, tutar in (("TRY", 369236.03), ("USD", 15609.82)):
        conn.execute("""
            INSERT INTO nakit_bakiye (user_id, para_birimi, araciKurum, tutar) VALUES (?,?,'Midas',?)
            ON CONFLICT(user_id, para_birimi, araciKurum) DO UPDATE SET tutar=excluded.tutar
        """, (uid, pb, tutar))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_zpx30_satis_2026_11_12(conn):
    """12.11.2026 ZPX30 satış: 1.000 pay x 199,75 (BIST, komisyon yok, tek seferlik)."""
    anahtar = "zpx30_satis_1000_2026_11_12"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='BIST' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = (son["hesap"] if son else "") or ""
    aracikurum = (son["araciKurum"] if son else "") or "Midas"
    adet, fiyat, tarih = 1000.0, 199.75, "2026-11-12"
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "ZPX30", "BIST", hesap, aracikurum, "Satış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Satış", 0.0), tarih, 0.0))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("ZPX30", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_midas_nakit_2026_11_12b(conn):
    """Midas nakit güncellemesi (12.11.2026, ikinci): TL 499.186,03, USD 15.609,82."""
    anahtar = "midas_nakit_2026_11_12b"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    for pb, tutar in (("TRY", 499186.03), ("USD", 15609.82)):
        conn.execute("""
            INSERT INTO nakit_bakiye (user_id, para_birimi, araciKurum, tutar)
            VALUES (?,?,'Midas',?)
            ON CONFLICT(user_id, para_birimi, araciKurum) DO UPDATE SET tutar=excluded.tutar
        """, (uid, pb, tutar))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_dly_gecmis_fiyat_2026_11_13(conn):
    """DLY için eksik TEFAS fiyat geçmişi (2-12 Kas). Günlük getiri doğru önceki günü baz alsın diye."""
    anahtar = "dly_gecmis_fiyat_2026_11_13"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    fiyatlar = [
        ("2026-11-02", 6.518363), ("2026-11-03", 6.523585), ("2026-11-04", 6.530329),
        ("2026-11-05", 6.537663), ("2026-11-06", 6.544201), ("2026-11-09", 6.562822),
        ("2026-11-10", 6.569089), ("2026-11-11", 6.575795), ("2026-11-12", 6.582152),
        ("2026-11-13", 6.588544),
    ]
    for tarih, fiyat in fiyatlar:
        conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                     ("DLY", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _islem_tutari(adet, fiyat, alissat, komisyon):
    """Alışta komisyon maliyete eklenir (toplam ödeme), satışta net tahsilattan düşülür.
    Böylece maliyet ve net yatırım hesapları tutar üzerinden doğru çalışır."""
    brut = adet * fiyat
    return brut + komisyon if alissat == "Alış" else brut - komisyon


def _tek_seferlik_smh_tutar(conn):
    """29.10.2026 SMH alımının tutarını komisyon dahil (toplam ödeme) olarak günceller."""
    anahtar = "smh_tutar_komisyonlu_2026_10_29"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    conn.execute("""
        UPDATE islemler SET tutar = adet*fiyat + komisyon
        WHERE sembol='SMH' AND tur='ABD' AND tarih='2026-10-29' AND alissat='Alış' AND adet=5
    """)
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_smh_komisyon(conn):
    """29.10.2026 SMH alımının işlem ücreti ($1,50) kaydı."""
    anahtar = "smh_komisyon_2026_10_29"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    conn.execute("""
        UPDATE islemler SET komisyon=1.5
        WHERE sembol='SMH' AND tur='ABD' AND tarih='2026-10-29' AND alissat='Alış' AND adet=5
    """)
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_smh_islemi(conn):
    """Bir kez eklenen veri: 29.10.2026 VanEck Semiconductor ETF (SMH) limit alış.
    Kayıt tek kullanıcılı ABD işlemleri olan hesaba eklenir; bir kez çalışır,
    sonradan silinirse tekrar eklenmez."""
    anahtar = "smh_limit_alis_2026_10_29"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 560.0, "2026-10-29", 1.5
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "SMH", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("SMH", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def hash_pw(pw):
    return hashlib.sha256(pw.encode()).hexdigest()

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login", next=request.full_path))
        return f(*args, **kwargs)
    return decorated

def bugun():
    return datetime.now(ZoneInfo("Europe/Istanbul")).date()

# Vergi muaf fonlar (Hisse Senedi Yoğun Fon sınıfındaki fonlarda stopaj yok)
# Artık Ayarlar sayfasından yönetiliyor (fon_vergi_durumu tablosu); bu liste
# sadece ilk kurulumda tabloyu doldurmak için varsayılan tohum verisidir.
VERGISIZ_FONLAR_VARSAYILAN = {"PHE", "TTE", "YHZ", "KHA", "THF"}
VERGI_ORANI = 0.175  # %17.5


def fon_vergisiz_kodlari():
    """Stopajdan muaf (Hisse Senedi Yoğun Fon) olarak işaretlenmiş fon kodlarını döner."""
    with get_db() as conn:
        rows = conn.execute("SELECT fon_kod FROM fon_vergi_durumu").fetchall()
    return {r["fon_kod"] for r in rows}


def fiyatlar_takip_sembolleri(user_id):
    """Fiyatlar sayfasında takip edilecek sembolleri döner: işlem geçmişindeki
    semboller + manuel eklenenler, manuel gizlenenler hariç. {sembol: tur} döner."""
    with get_db() as conn:
        islem_rows = conn.execute(
            "SELECT DISTINCT sembol, tur FROM islemler WHERE user_id=?", (user_id,)).fetchall()
        ekstra_rows = conn.execute(
            "SELECT sembol, tur FROM fiyat_takip_ekstra WHERE user_id=?", (user_id,)).fetchall()
        gizli_rows = conn.execute(
            "SELECT sembol FROM fiyat_takip_gizli WHERE user_id=?", (user_id,)).fetchall()
    tur_map = {r["sembol"]: r["tur"] for r in islem_rows}
    for r in ekstra_rows:
        tur_map.setdefault(r["sembol"], r["tur"])
    gizli = {r["sembol"] for r in gizli_rows}
    return {s: t for s, t in tur_map.items() if s not in gizli}

# Fon detay bilgileri (Alış/Satış Valörü, Risk Değeri, Valör atlama saati) — statik,
# KAP'ın resmi "Genel Bilgiler" sayfasındaki "Alım Satım Saatleri" ve "Risk Değeri"
# tablolarından alınmıştır (kap.org.tr/tr/fon-bilgileri/genel/{fon-slug}). Kullanıcıdan
# bir arayüz üzerinden istenmez; kod içinde elle güncellenir.
# Kaynaklar: TLY https://kap.org.tr/en/fon-bilgileri/genel/tly-tera-portfoy-birinci-serbest-fon
#            PHE https://kap.org.tr/tr/fon-bilgileri/genel/phe-pusula-portfoy-hisse-senedi-fonu-hisse-senedi-yogun-fon
#            PBR https://kap.org.tr/tr/fon-bilgileri/genel/pbr-pusula-portfoy-birinci-degisken-fon
#            TTE https://kap.org.tr/tr/fon-bilgileri/genel/tte-is-portfoy-bist-teknoloji-agirlik-sinirlamali-endeksi-hisse-senedi-tl-fonu-hisse-senedi-yogun-fon
#            KHA TEFAS fon bilgi kartı (kullanıcı tarafından paylaşıldı)
FON_DETAY_BILGI = {
    "TLY": {"alis_valoru": "T+1", "satis_valoru": "T+2", "risk_degeri": "7/7", "son_emir_saati": "13:00"},
    "PHE": {"alis_valoru": "T+1", "satis_valoru": "T+2", "risk_degeri": "6/7", "son_emir_saati": "13:30"},
    "PBR": {"alis_valoru": "T+1", "satis_valoru": "T+2", "risk_degeri": "4/7", "son_emir_saati": "13:30"},
    "TTE": {"alis_valoru": "T+1", "satis_valoru": "T+2", "risk_degeri": "7/7", "son_emir_saati": "13:30"},
    "YHZ": {"alis_valoru": "T+1", "satis_valoru": "T+2", "risk_degeri": "6/7", "son_emir_saati": "13:30"},
    "KHA": {"alis_valoru": "T+1", "satis_valoru": "T+2", "risk_degeri": "6/7", "son_emir_saati": "13:30"},
}
# ── Fon İçerik Analizi ────────────────────────────────────────────────────────
# Her fonun hisse bazlı ağırlıkları (%). KAP'ta yayınlanan resmi aylık Portföy
# Dağılım Raporu'ndan (Haziran 2026) alınmıştır — ayda bir güncellenir, günlük
# değişmez. Fiyat/günlük değişim kısmı ise sayfa her açıldığında (veya
# "Güncelle" ile) canlı çekilir. Ağırlıklar KAP raporundaki "GRUP (%)" (fonun
# toplam portföy değerine göre) sütunundan, aynı hissenin birden fazla
# işlem/lot satırı toplanarak hesaplanmıştır; her fon için KAP'ın kendi grup
# toplamıyla (GRUP TOPLAMI) tek tek doğrulanmıştır.
FON_ICERIK = {
    "TLY": {
        "ad": "Tera Portföy Birinci Serbest Fon (TLY)",
        "hisseler": [
            ("DSTKF", 22.69), ("OZATD", 14.17), ("PEKGY", 7.66), ("TEHOL", 7.07),
            ("TERA", 6.57), ("TRHOL", 5.55), ("ANELE", 1.98), ("SELEC", 1.03),
            ("SVGYO", 0.51), ("ALKLC", 0.53), ("HEDEF", 0.27), ("MANAS", 0.14),
            ("DAPGM", 0.07), ("TMPOL", 0.01), ("EUPWR", 0.01), ("EFOR", 0.00),
            ("EUREN", 0.00), ("GESAN", 0.00),
        ],
    },
    "PHE": {
        "ad": "Pusula Portföy Hisse Senedi Fonu (PHE)",
        "hisseler": [
            ("KTLEV", 9.12), ("ODINE", 9.01), ("GUNDG", 8.46), ("PASEU", 6.31),
            ("HEDEF", 4.86), ("THYAO", 4.51), ("AKBNK", 3.85), ("TRALT", 3.68),
            ("YKBNK", 3.44), ("BALSU", 2.73), ("DSTKF", 2.64), ("ISCTR", 2.51),
            ("ANELE", 2.09), ("TATEN", 1.77), ("MGROS", 1.67), ("SAHOL", 1.65),
            ("BIMAS", 1.51), ("TCELL", 1.44), ("KCHOL", 1.33), ("TTKOM", 1.30),
            ("GARAN", 1.23), ("PEKGY", 0.74), ("PGSUS", 0.72), ("ALKLC", 0.61),
            ("DAPGM", 0.57), ("BRSAN", 0.41), ("AKSEN", 0.40), ("ENKAI", 0.37),
            ("IZENR", 0.35), ("IZFAS", 0.35), ("TAVHL", 0.34), ("TERA", 0.27),
            ("ALVES", 0.18), ("TRHOL", 0.12), ("MOPAS", 0.08), ("EREGL", 0.05),
            ("TRMET", 0.04), ("GUBRF", 0.03), ("BETAE", 0.03), ("TURSG", 0.00),
        ],
    },
    "TTE": {
        "ad": "İş Portföy BIST Teknoloji Endeksi (TTE)",
        "hisseler": [
            ("ODINE", 19.39), ("ASELS", 18.31), ("MIATK", 3.92), ("MANAS", 3.67),
            ("ARDYZ", 2.85), ("LOGO", 3.16), ("DOFRB", 3.10), ("INDES", 2.76),
            ("PATEK", 2.48), ("NETCD", 2.34), ("ALTNY", 2.28), ("MCARD", 1.45),
            ("HTTBT", 1.66), ("SDTTR", 1.57), ("ATATP", 1.52), ("KAREL", 1.34),
            ("LINK", 1.35), ("REEDR", 1.33), ("PAPIL", 1.23), ("FONET", 1.17),
            ("BINBN", 1.11), ("MOBTL", 1.04), ("EMPAE", 1.03), ("EDATA", 0.98),
            ("ESCOM", 0.97), ("KRONT", 0.91), ("PENTA", 0.75), ("FORTE", 0.77),
            ("ALCTL", 0.81), ("VBTYZ", 0.56), ("NETAS", 0.55), ("ARENA", 0.53),
            ("DGATE", 0.53), ("KFEIN", 0.52), ("ONRYT", 0.47), ("AZTEK", 0.46),
            ("MTRKS", 0.42), ("INGRM", 0.41), ("PKART", 0.40), ("SMART", 0.36),
            ("OBASE", 0.20), ("DESPC", 0.18),
        ],
    },
}


_FON_ADI_CACHE = {}

# KAP'ın canlı arama uç noktaları her fon için güvenilir sonuç dönmüyor (örn. PBR) —
# bilinen doğru unvanları burada statik tutup önce bunlara bakıyoruz.
FON_ADI_BILINEN = {
    "PBR": "Pusula Portföy Birinci Değişken Fon",
    "YHZ": "Yapı Kredi Portföyü BIST Teknoloji Endeksi",
    "PHE": "Pusula Portföy Hisse Senedi Fonu (Hisse Senedi Yoğun Fon)",
    "TTE": "İş Portföy BIST Teknoloji (Hisse Senedi Yoğun Fon)",
    "KHA": "KHA-Pardus İkinci Hisse Senedi Fonu (HSYF)",
}

def _fon_adi_tamamla(fon_kodu, mevcut_ad):
    """DB'deki fon adı eksik/sadece kod ise (eski kayıtlar — örn. PDF ile eklenmiş
    ve o zamanlar isim çekilmemiş fonlar), önce FON_ADI_BILINEN'e, yoksa KAP'tan
    canlı sorguya bakıp 'Ad (KOD)' formatına tamamlar. Sonucu önbellekte tutar;
    KAP'a ulaşılamazsa sessizce eski adla devam eder."""
    if mevcut_ad and mevcut_ad.strip().upper() not in (fon_kodu.upper(), ""):
        return fon_adi_formatla(mevcut_ad, fon_kodu)
    if fon_kodu in FON_ADI_BILINEN:
        return fon_adi_formatla(FON_ADI_BILINEN[fon_kodu], fon_kodu)
    if fon_kodu in _FON_ADI_CACHE:
        return _FON_ADI_CACHE[fon_kodu]
    unvan = None
    try:
        _, unvan, _ = kap_client.kap_fon_oid_bul(fon_kodu)
    except Exception:
        pass
    sonuc = fon_adi_formatla(unvan, fon_kodu)
    _FON_ADI_CACHE[fon_kodu] = sonuc
    return sonuc


def fon_silinenleri_getir():
    with get_db() as conn:
        satirlar = conn.execute("SELECT fon_kod FROM fon_silinen").fetchall()
    return {s["fon_kod"] for s in satirlar}


def fon_tum_kompozisyonlari_getir():
    """FON_ICERIK (hardcoded, doğrulanmış) + DB'ye KAP'tan otomatik eklenmiş fonları
    birleştirir. Aynı fon kodu DB'de varsa (yeniden çekilmiş/güncellenmiş), DB'deki
    veri hardcoded olanın üzerine yazar. Kullanıcı tarafından silinmiş fonlar
    (fon_silinen tablosu) sonuçtan çıkarılır.
    """
    birlesik = {k: dict(v) for k, v in FON_ICERIK.items()}
    with get_db() as conn:
        satirlar = conn.execute(
            "SELECT fon_kod, fon_ad, hisse_kod, agirlik, donem FROM fon_kompozisyon ORDER BY fon_kod, agirlik DESC"
        ).fetchall()
    db_fonlar = {}
    for s in satirlar:
        fk = s["fon_kod"]
        if fk not in db_fonlar:
            db_fonlar[fk] = {"ad": _fon_adi_tamamla(fk, s["fon_ad"]), "hisseler": [], "donem": s["donem"]}
        db_fonlar[fk]["hisseler"].append((s["hisse_kod"], s["agirlik"]))
    birlesik.update(db_fonlar)
    silinenler = fon_silinenleri_getir()
    for fk in silinenler:
        birlesik.pop(fk, None)
    return birlesik


def fon_getiri_cache_getir():
    """DB'deki getiri cache'ini okur (ağa gitmez, hızlı). Sayfa yüklenirken bu kullanılır."""
    with get_db() as conn:
        satirlar = conn.execute(
            "SELECT fon_kod, getiri_hafta, getiri_1ay, getiri_3ay, getiri_6ay, getiri_1yil, "
            "getiri_yilbasi, guncelleme_tarihi FROM fon_getiri_cache"
        ).fetchall()
    return {s["fon_kod"]: dict(s) for s in satirlar}


def fon_getiri_yenile(fon_kod, max_yas_saat=6):
    """Bir fon için getiri cache'i eskiyse (veya hiç yoksa) TEFAS'tan tazeler.
    Sadece 'Fiyat Güncelle' butonuna basıldığında çağrılır — sayfa GET'inde asla
    ağa gidilmez. Her fon için sabit sayıda (5) hafif/hızlı istek yapılır."""
    with get_db() as conn:
        satir = conn.execute(
            "SELECT guncelleme_tarihi FROM fon_getiri_cache WHERE fon_kod = ?", (fon_kod,)
        ).fetchone()
    if satir:
        try:
            son_guncelleme = datetime.fromisoformat(satir["guncelleme_tarihi"])
            if datetime.now() - son_guncelleme < timedelta(hours=max_yas_saat):
                return  # yeterince güncel, tekrar TEFAS'a gitme
        except Exception:
            pass
    try:
        veri = fon_getiri_hesapla(fon_kod)
    except Exception:
        veri = None
    if not veri:
        # TEFAS'tan bu fon için veri gelmedi (kod uyuşmazlığı, TEFAS'a hiç
        # dağıtılmıyor olması vb.). Denemenin zaman damgasını yine de kaydet —
        # aksi halde bu fon her tıklamada baştan sona (7 istek, ~1.5 dk) tekrar
        # denenir ve tüm butonun süresini şişirir. Bir sonraki normal tazeleme
        # döngüsünde (max_yas_saat sonra) tekrar denenecek.
        with get_db() as conn:
            conn.execute(
                "INSERT INTO fon_getiri_cache (fon_kod, guncelleme_tarihi) VALUES (?, datetime('now')) "
                "ON CONFLICT(fon_kod) DO UPDATE SET guncelleme_tarihi=excluded.guncelleme_tarihi",
                (fon_kod,),
            )
        return
    with get_db() as conn:
        conn.execute(
            "INSERT INTO fon_getiri_cache (fon_kod, son_fiyat, getiri_hafta, getiri_1ay, getiri_3ay, getiri_6ay, getiri_1yil, getiri_yilbasi, guncelleme_tarihi) "
            "VALUES (?,?,?,?,?,?,?,?, datetime('now')) "
            "ON CONFLICT(fon_kod) DO UPDATE SET "
            "son_fiyat=excluded.son_fiyat, getiri_hafta=excluded.getiri_hafta, getiri_1ay=excluded.getiri_1ay, getiri_3ay=excluded.getiri_3ay, "
            "getiri_6ay=excluded.getiri_6ay, getiri_1yil=excluded.getiri_1yil, getiri_yilbasi=excluded.getiri_yilbasi, guncelleme_tarihi=excluded.guncelleme_tarihi",
            (fon_kod, veri.get("son_fiyat"), veri.get("getiri_hafta"), veri.get("getiri_1ay"), veri.get("getiri_3ay"),
             veri.get("getiri_6ay"), veri.get("getiri_1yil"), veri.get("getiri_yilbasi")),
        )


def fon_sira_map_getir():
    with get_db() as conn:
        satirlar = conn.execute("SELECT fon_kod, sira FROM fon_bilgi WHERE sira IS NOT NULL").fetchall()
    return {s["fon_kod"]: s["sira"] for s in satirlar}


def fon_icerik_hesapla():
    """Her fon için tüm hisselerin güncel fiyat/değişimini çekip katkı hesaplar."""
    tum_fonlar = fon_tum_kompozisyonlari_getir()
    tum_semboller = []
    for fon in tum_fonlar.values():
        for kod, _ in fon["hisseler"]:
            tum_semboller.append(kod)
    fiyatlar = fetch_fon_icerik_fiyatlari(tum_semboller)
    sira_map = fon_sira_map_getir()
    getiri_cache = fon_getiri_cache_getir()
    vergisiz_kodlar = fon_vergisiz_kodlari()

    sonuc = {}
    for fon_kod, fon in tum_fonlar.items():
        satirlar = []
        toplam_katki = 0.0
        hisse_agirlik_toplam = 0.0
        for kod, agirlik in fon["hisseler"]:
            veri = fiyatlar.get(kod)
            degisim = veri["degisim"] if veri else None
            fiyat = veri["fiyat"] if veri else None
            isim = veri.get("isim") if veri else None
            katki = (agirlik * degisim / 100.0) if degisim is not None else None
            if katki is not None:
                toplam_katki += katki
            hisse_agirlik_toplam += agirlik
            satirlar.append({
                "kod": kod, "agirlik": agirlik, "fiyat": fiyat,
                "degisim": degisim, "katki": katki, "isim": isim,
            })
        satirlar.sort(key=lambda x: (x["katki"] is None, -(x["katki"] or 0)))
        detay = FON_DETAY_BILGI.get(fon_kod, {})
        getiri = getiri_cache.get(fon_kod, {})
        diger_toplam = round(max(0.0, 100.0 - hisse_agirlik_toplam), 2)
        sonuc[fon_kod] = {
            "ad": fon["ad"], "ad_gosterim": fon_adi_kod_tekrarsiz(fon["ad"], fon_kod),
            "satirlar": satirlar, "toplam_katki": round(toplam_katki, 3),
            "bilgi": {
                "alis_valoru": detay.get("alis_valoru"),
                "satis_valoru": detay.get("satis_valoru"),
                "risk_degeri": detay.get("risk_degeri"),
                "son_emir_saati": detay.get("son_emir_saati"),
                "stopaj_orani": (
                    "%0" if fon_kod in vergisiz_kodlar
                    else f"%{VERGI_ORANI * 100:.1f}".replace(".", ",")
                ),
                "hisse_agirlik_toplam": round(hisse_agirlik_toplam, 2),
                "diger_varlik_toplam": diger_toplam,
                "getiri_1ay": getiri.get("getiri_1ay"),
                "getiri_3ay": getiri.get("getiri_3ay"),
                "getiri_6ay": getiri.get("getiri_6ay"),
                "getiri_1yil": getiri.get("getiri_1yil"),
                "getiri_hafta": getiri.get("getiri_hafta"),
                "getiri_yilbasi": getiri.get("getiri_yilbasi"),
                "kap_donem": fon.get("donem"),
            },
        }

    # Kullanıcının sürükleyip belirlediği sıraya göre diz; sırası kaydedilmemiş
    # fonlar (yeni eklenenler) en sona, kendi aralarındaki doğal sıra korunarak eklenir.
    siralanmis_kodlar = sorted(sonuc.keys(), key=lambda k: (sira_map.get(k, 10**6), k))
    return {k: sonuc[k] for k in siralanmis_kodlar}


def net_kar(sembol, tur, kar_zarar):
    """Vergi sonrası net kar hesapla."""
    if tur == "BIST":
        return kar_zarar  # BIST'te stopaj yok
    if tur == "ABD":
        return None  # Değişken vergi, sonradan ödeniyor
    if tur != "FON":
        return kar_zarar
    if sembol in fon_vergisiz_kodlari():
        return kar_zarar  # Vergisiz
    if kar_zarar > 0:
        return kar_zarar * (1 - VERGI_ORANI)
    return kar_zarar

def get_usd_try():
    """Güncel USD/TRY kurunu Yahoo Finance'den çek."""
    try:
        import requests as req
        r = req.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/USDTRY=X?interval=1d&range=2d",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=8
        )
        if r.status_code == 200:
            closes = r.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
            for c in reversed(closes):
                if c:
                    return round(float(c), 4)
    except Exception:
        pass
    return None


    return datetime.now(ZoneInfo("Europe/Istanbul")).date()

# ── Getiri Hesaplama ──────────────────────────────────────────────────────────

def get_fiyat(sembol, tarih_str):
    """Verilen tarih veya öncesindeki en yakın fiyatı döndür."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT fiyat FROM fiyat_gecmisi
            WHERE sembol=? AND tarih<=?
            ORDER BY tarih DESC LIMIT 1
        """, (sembol, tarih_str)).fetchone()
    return row["fiyat"] if row else None

def get_son_fiyat(sembol):
    with get_db() as conn:
        row = conn.execute("""
            SELECT fiyat FROM fiyat_gecmisi
            WHERE sembol=?
            ORDER BY tarih DESC LIMIT 1
        """, (sembol,)).fetchone()
    return row["fiyat"] if row else None

def get_son_iki_fiyat(sembol):
    """Son iki FARKLI tarihli fiyat kaydini (en son ve bir onceki) dondurur.
    'Bir onceki' burada takvimde dun degil, fiyat_gecmisi'ndeki bir onceki
    KAYITLI tarihtir — boylece hafta sonu/henuz o gunku fiyat cekilmemisken
    (orn. ABD borsasi kapanmadan/cron calismadan once) gunluk getiri 0
    gorunmez, en son iki islem gunu arasindaki gercek degisim gosterilir."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT fiyat, tarih FROM fiyat_gecmisi
            WHERE sembol=?
            ORDER BY tarih DESC LIMIT 2
        """, (sembol,)).fetchall()
    son_fiyat = rows[0]["fiyat"] if len(rows) > 0 else None
    son_tarih = rows[0]["tarih"] if len(rows) > 0 else None
    onceki_fiyat = rows[1]["fiyat"] if len(rows) > 1 else None
    onceki_tarih = rows[1]["tarih"] if len(rows) > 1 else None
    return son_fiyat, son_tarih, onceki_fiyat, onceki_tarih

def hesapla_portfoy(user_id, hesap_filtre="Hepsi"):
    """Her sembol için portföy pozisyonunu hesapla.
    Sıfırlama mantığı: pozisyon 0'a düşünce maliyet sıfırlanır,
    sonraki alışlar yeni pozisyon olarak hesaplanır.
    """
    with get_db() as conn:
        if hesap_filtre == "Hepsi":
            rows = conn.execute("""
                SELECT sembol, tur, alissat, adet, tutar, tarih
                FROM islemler WHERE user_id=?
                ORDER BY sembol, tarih ASC
            """, (user_id,)).fetchall()
        else:
            rows = conn.execute("""
                SELECT sembol, tur, alissat, adet, tutar, tarih
                FROM islemler WHERE user_id=? AND hesap=?
                ORDER BY sembol, tarih ASC
            """, (user_id, hesap_filtre)).fetchall()

    # Her sembol için işlemleri tarih sırasıyla işle, pozisyon sıfırlanınca resetle
    sembol_islemler = {}
    for r in rows:
        s = r["sembol"]
        if s not in sembol_islemler:
            sembol_islemler[s] = {"tur": r["tur"], "islemler": []}
        sembol_islemler[s]["islemler"].append(r)

    bugun_str = str(bugun())

    pozisyonlar = {}
    for sembol, data in sembol_islemler.items():
        kalan_adet = 0.0
        kalan_maliyet = 0.0  # ağırlıklı ortalama yöntemiyle güncel maliyet bazı
        alis_adet = 0.0
        satis_adet = 0.0
        bugun_net_adet = 0.0
        ilk_alis_tarihi = None
        for r in data["islemler"]:
            if r["alissat"] == "Alış":
                kalan_adet += r["adet"]
                kalan_maliyet += r["tutar"]
                alis_adet += r["adet"]
                if ilk_alis_tarihi is None:
                    ilk_alis_tarihi = r["tarih"]
                if r["tarih"] == bugun_str:
                    bugun_net_adet += r["adet"]
            else:
                # Satılan adedin maliyeti: satış TUTARI değil, o ana kadarki
                # ağırlıklı ortalama birim maliyet üzerinden hesaplanır.
                if kalan_adet > 0:
                    ortalama_birim_maliyet = kalan_maliyet / kalan_adet
                else:
                    ortalama_birim_maliyet = 0.0
                satilan_maliyet = ortalama_birim_maliyet * r["adet"]
                kalan_maliyet -= satilan_maliyet
                kalan_adet -= r["adet"]
                satis_adet += r["adet"]
                if r["tarih"] == bugun_str:
                    bugun_net_adet -= r["adet"]
            # Pozisyon sıfırlandıysa (veya negatife düştüyse) resetle
            if kalan_adet <= 0.0001:
                kalan_adet = 0.0
                kalan_maliyet = 0.0
                alis_adet = 0.0
                satis_adet = 0.0
                bugun_net_adet = 0.0
                ilk_alis_tarihi = None
        pozisyonlar[sembol] = {
            "alis_adet": alis_adet,
            "satis_adet": satis_adet,
            "kalan_maliyet": max(0.0, kalan_maliyet),
            "tur": data["tur"],
            "bugun_net_adet": bugun_net_adet,
            "ilk_alis_tarihi": ilk_alis_tarihi,
        }

    dun_str = str(bugun() - timedelta(days=1))
    hafta_str = str(bugun() - timedelta(days=7))
    ay_str = str(bugun() - timedelta(days=30))
    uc_ay_str = str(bugun() - timedelta(days=90))
    yilbasi_str = f"{bugun().year}-01-01"

    sonuclar = []
    vergisiz_kodlar = fon_vergisiz_kodlari()
    for sembol, p in pozisyonlar.items():
        kalan_adet = p["alis_adet"] - p["satis_adet"]
        if kalan_adet <= 0:
            continue
        son_fiyat, son_fiyat_tarihi, onceki_fiyat, _ = get_son_iki_fiyat(sembol)
        if not son_fiyat:
            continue

        tur = p["tur"]
        para_birimi = "USD" if tur == "ABD" else "TRY"
        mevcut_deger = kalan_adet * son_fiyat
        maliyet = p["kalan_maliyet"]
        kar_zarar = mevcut_deger - maliyet

        # Gunun fiyati henuz gelmediyse (son kayitli tarih dunden eskiyse,
        # yani bugun icin fiyat_gecmisi'ne henuz yazilmadiysa) fiyat_gecmisi'ndeki
        # bir onceki kayitli fiyatla karsilastir; boylece piyasa/cron henuz
        # guncellenmemisken gunluk getiri 0 degil, en son gerceklesen degisim
        # olarak gorunur.
        if son_fiyat_tarihi and son_fiyat_tarihi < bugun_str:
            dun_fiyat = onceki_fiyat
        else:
            dun_fiyat = get_fiyat(sembol, dun_str)
        # Yatırım fonlarında T+1 valör: bugün alınan adet için henüz günlük getiri başlamamıştır.
        # Ama bugünden ÖNCE elde olan adet için günlük getiri normal şekilde hesaplanmalı.
        if tur == "FON":
            bugun_net_adet = p.get("bugun_net_adet", 0.0)
            # Eski (bugünden önceki) adet: negatif olmasın diye sınırla
            eski_adet = kalan_adet - bugun_net_adet
            if eski_adet < 0:
                eski_adet = 0.0
            if eski_adet > kalan_adet:
                eski_adet = kalan_adet
        else:
            eski_adet = kalan_adet

        if dun_fiyat and eski_adet > 0:
            gunluk_tl = (son_fiyat - dun_fiyat) * eski_adet
            gunluk_yuzde = ((son_fiyat / dun_fiyat) - 1) * 100
        else:
            gunluk_tl = 0
            gunluk_yuzde = 0

        def donemsel(ref_str):
            ref_fiyat = get_fiyat(sembol, ref_str)
            if not ref_fiyat or ref_fiyat == 0:
                return None, None
            tl = (son_fiyat - ref_fiyat) * kalan_adet
            yuzde = ((son_fiyat / ref_fiyat) - 1) * 100
            return tl, yuzde

        hafta_tl, hafta_pct = donemsel(hafta_str)
        ay_tl, ay_pct = donemsel(ay_str)
        uc_ay_tl, uc_ay_pct = donemsel(uc_ay_str)
        yb_tl, yb_pct = donemsel(yilbasi_str)

        ilk_alis_tarihi = p.get("ilk_alis_tarihi")
        gun_sayisi = None
        yillik_getiri_pct = None
        if ilk_alis_tarihi:
            gun_sayisi = (bugun() - date.fromisoformat(ilk_alis_tarihi)).days
            if gun_sayisi > 0 and maliyet > 0 and mevcut_deger > 0:
                yillik_getiri_pct = ((mevcut_deger / maliyet) ** (365.0 / gun_sayisi) - 1) * 100

        sonuclar.append({
            "sembol": sembol,
            "tur": tur,
            "para_birimi": para_birimi,
            "kalan_adet": kalan_adet,
            "alis_maliyet": maliyet,
            "son_fiyat": son_fiyat,
            "mevcut_deger": mevcut_deger,
            "kar_zarar": kar_zarar,
            "net_kar": net_kar(sembol, tur, kar_zarar),
            "vergisiz": (tur == "BIST") or (sembol in vergisiz_kodlar),
            "abd_vergi": tur == "ABD",
            "gunluk_tl": gunluk_tl,
            "gunluk_yuzde": gunluk_yuzde,
            "son_fiyat_tarihi": son_fiyat_tarihi,
            "hafta_tl": hafta_tl, "hafta_pct": hafta_pct,
            "ay_tl": ay_tl, "ay_pct": ay_pct,
            "uc_ay_tl": uc_ay_tl, "uc_ay_pct": uc_ay_pct,
            "yb_tl": yb_tl, "yb_pct": yb_pct,
            "ilk_alis_tarihi": ilk_alis_tarihi,
            "gun_sayisi": gun_sayisi,
            "yillik_getiri_pct": yillik_getiri_pct,
        })
    return sonuclar

def usdtry_gecmis_doldur():
    """USDTRY gecmis kurunu bir kerelik Yahoo Finance'ten cekip fiyat_gecmisi tablosuna
    sembol='USDTRY' olarak yazar (aylik getiri grafiginde para birimi cevirisi icin)."""
    try:
        import requests as req
        r = req.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/USDTRY=X?interval=1d&range=2y",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10
        )
        if r.status_code == 200:
            result = r.json()["chart"]["result"][0]
            ts = result.get("timestamp") or []
            closes = result["indicators"]["quote"][0]["close"]
            with get_db() as conn:
                for t, c in zip(ts, closes):
                    if c:
                        tarih = datetime.utcfromtimestamp(t).strftime("%Y-%m-%d")
                        conn.execute(
                            "INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                            ("USDTRY", tarih, round(float(c), 4))
                        )
    except Exception:
        pass

def get_usdtry_gecmis(tarih_str):
    """Verilen tarih (veya oncesi) icin USD/TRY kurunu dondurur."""
    return get_fiyat("USDTRY", tarih_str)


def portfoy_deger_tarihte(user_id, hesap_filtre, tarih_str):
    """Belirli bir geçmiş tarihte (o tarihe kadarki işlemlere ve o tarihteki
    fiyatlara/kura göre) portföyün toplam TL değerini hesaplar."""
    with get_db() as conn:
        if hesap_filtre == "Hepsi":
            rows = conn.execute("""
                SELECT sembol, tur, alissat, adet, tarih
                FROM islemler WHERE user_id=? AND tarih<=?
                ORDER BY sembol, tarih ASC
            """, (user_id, tarih_str)).fetchall()
        else:
            rows = conn.execute("""
                SELECT sembol, tur, alissat, adet, tarih
                FROM islemler WHERE user_id=? AND hesap=? AND tarih<=?
                ORDER BY sembol, tarih ASC
            """, (user_id, hesap_filtre, tarih_str)).fetchall()

    sembol_islemler = {}
    for r in rows:
        s = r["sembol"]
        if s not in sembol_islemler:
            sembol_islemler[s] = {"tur": r["tur"], "adet": 0.0}
        if r["alissat"] == "Alış":
            sembol_islemler[s]["adet"] += r["adet"]
        else:
            sembol_islemler[s]["adet"] -= r["adet"]

    kur = get_usdtry_gecmis(tarih_str)
    detaylar = []
    toplam_tl = 0.0
    fiyat_eksik = []
    for sembol, data in sembol_islemler.items():
        kalan_adet = data["adet"]
        if kalan_adet <= 0.0001:
            continue
        fiyat = get_fiyat(sembol, tarih_str)
        if not fiyat:
            fiyat_eksik.append(sembol)
            continue
        tur = data["tur"]
        carpan = (kur or 0) if tur == "ABD" else 1.0
        deger_tl = kalan_adet * fiyat * carpan
        toplam_tl += deger_tl
        detaylar.append({
            "sembol": sembol, "adet": round(kalan_adet, 4), "fiyat": fiyat,
            "tur": tur, "deger_tl": round(deger_tl, 2),
        })
    detaylar.sort(key=lambda d: -d["deger_tl"])
    return {
        "tarih": tarih_str, "toplam_tl": round(toplam_tl, 2),
        "kur": kur, "detaylar": detaylar, "fiyat_eksik": fiyat_eksik,
    }

def hisse_gecmis_doldur(sembol, tur):
    """Bir ABD/BIST hissesi icin uzun donemli (5 yil) gunluk fiyat gecmisini Yahoo
    Finance'ten cekip fiyat_gecmisi tablosuna yazar. fetch_hisse_fiyatlari sadece son
    30 gunu cektigi icin, eski alis tarihleri ile cron'un duzenli calismaya basladigi
    tarih arasinda bosluk kalabiliyor; bu bosluk aylik getiride hatali sekilde
    'degisim yok (0)' olarak gorunmesine neden oluyor."""
    try:
        import requests as req
        yahoo_sembol = f"{sembol}.IS" if tur == "BIST" and not sembol.endswith(".IS") else sembol
        r = req.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sembol}?interval=1d&range=5y",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=15
        )
        if r.status_code == 200:
            result = r.json()["chart"]["result"][0]
            ts = result.get("timestamp") or []
            closes = result["indicators"]["quote"][0]["close"]
            with get_db() as conn:
                for t, c in zip(ts, closes):
                    if c:
                        tarih = datetime.utcfromtimestamp(t).strftime("%Y-%m-%d")
                        conn.execute(
                            "INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                            (sembol, tarih, round(float(c), 4))
                        )
    except Exception:
        pass

def _fiyat_gecmisi_yeterli_mi(sembol, baslangic, bitis):
    """Belirtilen aralikta o sembol icin en az birkac farkli tarihte fiyat kaydi var mi
    kontrol eder. Yoksa (bosluk varsa) gecmis doldurma tetiklenir."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT tarih) as c FROM fiyat_gecmisi WHERE sembol=? AND tarih BETWEEN ? AND ?",
            (sembol, baslangic, bitis)
        ).fetchone()
    return (row["c"] if row else 0) >= 3

def toplam_net_yatirim(user_id, tur_filtre, hesap_filtre="Hepsi"):
    """Tum zamanlar boyunca (tarih siniri olmadan) belirtilen tur icin net yatirilan
    nakit (alis tutari - satis tutari) hesaplar. Bu, 'ana para' (gercek cepten cikan
    toplam para) rakamidir. Bir pozisyon karla kapatilip baska bir fona/hisseye
    gecildiginde, hesapla_portfoy'daki 'kalan_maliyet' resetlenir ve gerceklesen kar
    o yeni pozisyonun maliyetine gomulur - bu da toplam kar/zarar kartinda gercek
    getiriyi dusuk gosterir. Bu fonksiyon yerine deger - toplam_net_yatirim kullanilarak
    gerceklesen + gerceklesmeyen TUM getiri (ana paraya gore) doğru hesaplanir."""
    with get_db() as conn:
        if hesap_filtre == "Hepsi":
            row = conn.execute("""
                SELECT SUM(CASE WHEN alissat='Alış' THEN tutar ELSE -tutar END) as net
                FROM islemler WHERE user_id=? AND tur=?
            """, (user_id, tur_filtre)).fetchone()
        else:
            row = conn.execute("""
                SELECT SUM(CASE WHEN alissat='Alış' THEN tutar ELSE -tutar END) as net
                FROM islemler WHERE user_id=? AND tur=? AND hesap=?
            """, (user_id, tur_filtre, hesap_filtre)).fetchone()
    return row["net"] or 0.0

def net_yatirim_araligi(user_id, tur_filtre, tarih_bas, tarih_bit):
    """Belirtilen tarih araliginda (dahil), belirtilen tur icin net yatirilan parayi
    (alis tutari - satis tutari) hesaplar. Aylik getiriden bu tutar cikarilarak, yeni
    para girisi/pozisyon acilisi 'getiri' gibi gorunmesi engellenir."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT SUM(CASE WHEN alissat='Alış' THEN tutar ELSE -tutar END) as net
            FROM islemler
            WHERE user_id=? AND tur=? AND tarih>=? AND tarih<=?
        """, (user_id, tur_filtre, tarih_bas, tarih_bit)).fetchone()
    return row["net"] or 0.0

def get_aylik_getiri(user_id):
    """Son 12 ay icin Yatirim Fonlari ve Amerikan Borsasi ayri ayri aylik kazanc serileri.
    Her ay icin hem TL hem USD karsiligi hesaplanir (o ayin sonundaki USD/TRY kuru ile)."""
    with get_db() as conn:
        var_mi = conn.execute(
            "SELECT 1 FROM fiyat_gecmisi WHERE sembol='USDTRY' LIMIT 1"
        ).fetchone()
    if not var_mi:
        usdtry_gecmis_doldur()

    bugun_d = bugun()
    pencere_basi_ay = (bugun_d.replace(day=1) - timedelta(days=11*28)).replace(day=1)
    kontrol_basi = str(pencere_basi_ay - timedelta(days=10))
    kontrol_bitis = str(pencere_basi_ay + timedelta(days=45))

    with get_db() as conn:
        abd_bist_semboller = conn.execute(
            "SELECT DISTINCT sembol, tur FROM islemler WHERE user_id=? AND tur IN ('ABD','BIST')",
            (user_id,)
        ).fetchall()
    for row in abd_bist_semboller:
        sembol, tur = row["sembol"], row["tur"]
        if not _fiyat_gecmisi_yeterli_mi(sembol, kontrol_basi, kontrol_bitis):
            hisse_gecmis_doldur(sembol, tur)

    fon_sonuclar = []
    abd_sonuclar = []
    for i in range(11, -1, -1):
        ay_basi = (bugun_d.replace(day=1) - timedelta(days=i*28)).replace(day=1)
        ay_sonu = (ay_basi.replace(month=ay_basi.month % 12 + 1, day=1) - timedelta(days=1)) if ay_basi.month < 12 \
            else ay_basi.replace(month=12, day=31)
        if ay_sonu > bugun_d:
            ay_sonu = bugun_d

        basi_tarih = str(ay_basi - timedelta(days=1))
        sonu_tarih = str(ay_sonu)
        donem_bas_tarih = str(ay_basi)
        kur = get_usdtry_gecmis(sonu_tarih) or get_usd_try() or None

        fon_basi = hesapla_portfoy_tarih(user_id, basi_tarih, "FON")
        fon_sonu = hesapla_portfoy_tarih(user_id, sonu_tarih, "FON")
        fon_net_yatirim = net_yatirim_araligi(user_id, "FON", donem_bas_tarih, sonu_tarih)
        # Sadece fiyat hareketinden kaynaklanan getiri: deger farkindan o donemki
        # net alis/satis (para giris/cikisini) cikar, yoksa yeni para girisi/pozisyon
        # acilisi da "getiri" gibi gorunur.
        fon_kazanc_try = (fon_sonu - fon_basi) - fon_net_yatirim
        fon_sonuclar.append({
            "ay": ay_basi.strftime("%b %Y"),
            "kazanc_try": fon_kazanc_try,
            "kazanc_usd": (fon_kazanc_try / kur) if kur else 0,
            "ay_basi_deger": fon_basi,
            "ay_sonu_deger": fon_sonu,
            "net_yatirim": fon_net_yatirim,
        })

        abd_basi_usd = hesapla_portfoy_tarih(user_id, basi_tarih, "ABD")
        abd_sonu_usd = hesapla_portfoy_tarih(user_id, sonu_tarih, "ABD")
        abd_net_yatirim = net_yatirim_araligi(user_id, "ABD", donem_bas_tarih, sonu_tarih)
        abd_kazanc_usd = (abd_sonu_usd - abd_basi_usd) - abd_net_yatirim
        abd_sonuclar.append({
            "ay": ay_basi.strftime("%b %Y"),
            "kazanc_usd": abd_kazanc_usd,
            "kazanc_try": (abd_kazanc_usd * kur) if kur else 0,
            "ay_basi_deger": abd_basi_usd,
            "ay_sonu_deger": abd_sonu_usd,
            "net_yatirim": abd_net_yatirim,
        })

    return fon_sonuclar, abd_sonuclar

def hesapla_portfoy_tarih(user_id, tarih_str, tur_filtre=None):
    """Belirli bir tarihteki portfoy degerini (native para biriminde), istenirse tek bir
    tur (FON/BIST/ABD) ile sinirli olarak hesapla."""
    with get_db() as conn:
        if tur_filtre:
            rows = conn.execute("""
                SELECT sembol,
                    SUM(CASE WHEN alissat='Alış' THEN adet ELSE -adet END) as net_adet
                FROM islemler
                WHERE user_id=? AND tarih<=? AND tur=?
                GROUP BY sembol
            """, (user_id, tarih_str, tur_filtre)).fetchall()
        else:
            rows = conn.execute("""
                SELECT sembol,
                    SUM(CASE WHEN alissat='Alış' THEN adet ELSE -adet END) as net_adet
                FROM islemler
                WHERE user_id=? AND tarih<=?
                GROUP BY sembol
            """, (user_id, tarih_str)).fetchall()
    toplam = 0
    for r in rows:
        if r["net_adet"] > 0:
            f = get_fiyat(r["sembol"], tarih_str)
            if f:
                toplam += r["net_adet"] * f
    return toplam

# ── Auth ──────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        with get_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if user and user["password_hash"] == hash_pw(password):
            session.permanent = True
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            nxt = request.args.get("next") or ""
            if nxt.startswith("/") and not nxt.startswith("//"):
                return redirect(nxt)
            return redirect(url_for("dashboard"))
        flash("Kullanıcı adı veya şifre hatalı.", "error")
    return render_template("login.html")

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        email = request.form.get("email","").strip()
        if len(password) < 6:
            flash("Şifre en az 6 karakter olmalı.", "error")
            return render_template("register.html")
        try:
            with get_db() as conn:
                conn.execute("INSERT INTO users (username,password_hash,email) VALUES (?,?,?)",
                             (username, hash_pw(password), email))
                user_id = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()["id"]
                # Varsayılan hesap ve aracı oluştur
                conn.execute("INSERT INTO hesaplar (user_id, ad) VALUES (?,?)", (user_id, username))
                conn.execute("INSERT INTO aracilar (user_id, ad) VALUES (?,?)", (user_id, "Midas"))
            session["user_id"] = user_id
            session["username"] = username
            return redirect(url_for("dashboard"))
        except sqlite3.IntegrityError:
            flash("Bu kullanıcı adı zaten alınmış.", "error")
    return render_template("register.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ── Dashboard ────────────────────────────────────────────────────────────────

@app.route("/dashboard/tarihte-deger")
@login_required
def dashboard_tarihte_deger():
    """Belirli bir geçmiş tarihte portföyün toplam TL değerini döner."""
    user_id = session["user_id"]
    hesap_filtre = request.args.get("hesap", "Hepsi")
    tarih_str = (request.args.get("tarih") or "").strip()
    try:
        datetime.strptime(tarih_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({"basarili": False, "hata": "Geçersiz tarih (YYYY-AA-GG)."}), 400
    sonuc = portfoy_deger_tarihte(user_id, hesap_filtre, tarih_str)
    return jsonify({"basarili": True, **sonuc})


@app.route("/dashboard/donem-getiri")
@login_required
def dashboard_donem_getiri():
    """Iki tarih arasindaki toplam getiriyi (yeni yatirimlar/cekimler haric,
    gercek deger artisi) hesaplar."""
    user_id = session["user_id"]
    hesap_filtre = request.args.get("hesap", "Hepsi")
    t1_str = (request.args.get("tarih1") or "").strip()
    t2_str = (request.args.get("tarih2") or "").strip()
    try:
        t1 = datetime.strptime(t1_str, "%Y-%m-%d")
        t2 = datetime.strptime(t2_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({"basarili": False, "hata": "Geçersiz tarih (YYYY-AA-GG)."}), 400
    if t1 > t2:
        return jsonify({"basarili": False, "hata": "Başlangıç tarihi bitiş tarihinden sonra olamaz."}), 400

    sonuc1 = portfoy_deger_tarihte(user_id, hesap_filtre, t1_str)
    sonuc2 = portfoy_deger_tarihte(user_id, hesap_filtre, t2_str)

    # Aradaki yeni yatirim/cekim, deger1'de zaten sayilan t1 gunu haric, t1'den
    # sonraki gunden t2'ye kadar (dahil) hesaplanir.
    ara_bas = (t1 + timedelta(days=1)).strftime("%Y-%m-%d")
    kur2 = sonuc2.get("kur") or get_usd_try() or 0

    def net_yatirim_tl(tur_filtre):
        if ara_bas > t2_str:
            return 0.0
        if hesap_filtre == "Hepsi":
            net = net_yatirim_araligi(user_id, tur_filtre, ara_bas, t2_str)
        else:
            with get_db() as conn:
                row = conn.execute("""
                    SELECT SUM(CASE WHEN alissat='Alış' THEN tutar ELSE -tutar END) as net
                    FROM islemler
                    WHERE user_id=? AND tur=? AND hesap=? AND tarih>=? AND tarih<=?
                """, (user_id, tur_filtre, hesap_filtre, ara_bas, t2_str)).fetchone()
            net = row["net"] or 0.0
        return net * kur2 if tur_filtre == "ABD" else net

    net_yatirim_toplam = net_yatirim_tl("FON") + net_yatirim_tl("BIST") + net_yatirim_tl("ABD")

    fark_tl = sonuc2["toplam_tl"] - sonuc1["toplam_tl"]
    getiri_tl = fark_tl - net_yatirim_toplam
    getiri_yuzde = (getiri_tl / sonuc1["toplam_tl"] * 100) if sonuc1["toplam_tl"] > 0 else None

    fiyat_eksik = sorted(set(sonuc1.get("fiyat_eksik", []) + sonuc2.get("fiyat_eksik", [])))

    return jsonify({
        "basarili": True,
        "tarih1": t1_str, "tarih2": t2_str,
        "deger1": sonuc1["toplam_tl"], "deger2": sonuc2["toplam_tl"],
        "net_yatirim": round(net_yatirim_toplam, 2),
        "getiri_tl": round(getiri_tl, 2),
        "getiri_yuzde": round(getiri_yuzde, 2) if getiri_yuzde is not None else None,
        "fiyat_eksik": fiyat_eksik,
    })


@app.route("/dashboard")
@login_required
def dashboard():
    user_id = session["user_id"]
    hesap_filtre = request.args.get("hesap", "Hepsi")

    with get_db() as conn:
        hesaplar = [r["hesap"] for r in conn.execute("""
            SELECT DISTINCT hesap FROM islemler
            WHERE user_id=? AND hesap IS NOT NULL AND hesap != ''
            ORDER BY hesap
        """, (user_id,)).fetchall()]

    portfoy = hesapla_portfoy(user_id, hesap_filtre)

    fon_portfoy  = [p for p in portfoy if p["tur"] == "FON"]
    bist_portfoy = [p for p in portfoy if p["tur"] == "BIST"]
    abd_portfoy  = [p for p in portfoy if p["tur"] == "ABD"]

    def en_guncel_tarih(pozisyonlar):
        tarihler = [p["son_fiyat_tarihi"] for p in pozisyonlar if p.get("son_fiyat_tarihi")]
        return max(tarihler) if tarihler else None

    fon_gunluk_tarihi = en_guncel_tarih(fon_portfoy)
    abd_gunluk_tarihi = en_guncel_tarih(abd_portfoy)

    usd_try = get_usd_try()

    for p in abd_portfoy:
        p["mevcut_deger_tl"] = p["mevcut_deger"] * usd_try if usd_try else None
        p["kar_zarar_tl"]    = p["kar_zarar"]    * usd_try if usd_try else None
        p["gunluk_tl_tl"]    = p["gunluk_tl"]    * usd_try if usd_try else None

    def s(lst, k): return sum(p[k] for p in lst if p.get(k) is not None)

    fon_deger       = s(fon_portfoy,  "mevcut_deger")
    bist_deger      = s(bist_portfoy, "mevcut_deger")
    abd_deger_usd   = s(abd_portfoy,  "mevcut_deger")
    abd_deger_tl    = abd_deger_usd * usd_try if usd_try else 0
    genel_toplam_tl = fon_deger + bist_deger + abd_deger_tl

    fon_gunluk      = s(fon_portfoy,  "gunluk_tl")
    bist_gunluk     = s(bist_portfoy, "gunluk_tl")
    abd_gunluk_usd  = s(abd_portfoy,  "gunluk_tl")
    abd_gunluk_tl   = abd_gunluk_usd * usd_try if usd_try else 0
    genel_gunluk_tl = fon_gunluk + bist_gunluk + abd_gunluk_tl

    # Toplam Kar/Zarar: acik pozisyonlarin toplam maliyeti degil, TUM ZAMANLAR
    # boyunca net yatirilan nakit (ana para) esas alinir. Boylece bir pozisyon
    # karla kapatilip yeniden yatirildiginda gerceklesen kar kaybolmuyor, ana
    # paraya gore gercek toplam getiri (gerceklesen + gerceklesmeyen) gosterilir.
    fon_ana_para     = toplam_net_yatirim(user_id, "FON",  hesap_filtre)
    bist_ana_para    = toplam_net_yatirim(user_id, "BIST", hesap_filtre)
    abd_ana_para_usd = toplam_net_yatirim(user_id, "ABD",  hesap_filtre)

    fon_kar         = fon_deger - fon_ana_para
    # Fon kartı NET: her fon için (tüm zamanlar kar) vergisiz değilse ve kar pozitifse %17,5 stopaj düşülür
    with get_db() as conn:
        if hesap_filtre == "Hepsi":
            _fon_rows = conn.execute("""SELECT sembol, SUM(CASE WHEN alissat='Alış' THEN tutar ELSE -tutar END) AS net
                FROM islemler WHERE user_id=? AND tur='FON' GROUP BY sembol""", (user_id,)).fetchall()
        else:
            _fon_rows = conn.execute("""SELECT sembol, SUM(CASE WHEN alissat='Alış' THEN tutar ELSE -tutar END) AS net
                FROM islemler WHERE user_id=? AND tur='FON' AND hesap=? GROUP BY sembol""", (user_id, hesap_filtre)).fetchall()
    _fon_mevcut = {p["sembol"]: p["mevcut_deger"] for p in fon_portfoy}
    fon_kar_net = sum(net_kar(r["sembol"], "FON", _fon_mevcut.get(r["sembol"], 0.0) - (r["net"] or 0.0))
                      for r in _fon_rows)
    bist_kar        = bist_deger - bist_ana_para
    abd_kar_usd     = abd_deger_usd - abd_ana_para_usd
    abd_kar_tl      = abd_kar_usd * usd_try if usd_try else 0
    genel_kar_tl    = fon_kar + bist_kar + abd_kar_tl

    fon_aylik, abd_aylik = get_aylik_getiri(user_id)

    with get_db() as conn:
        son_fiyat_tarihi = conn.execute(
            "SELECT MAX(tarih) as t FROM fiyat_gecmisi").fetchone()["t"] or "-"
        son_log = conn.execute(
            "SELECT * FROM price_fetch_log ORDER BY id DESC LIMIT 1").fetchone()
        nakit_rows = conn.execute(
            "SELECT para_birimi, SUM(tutar) AS tutar FROM nakit_bakiye WHERE user_id=? GROUP BY para_birimi", (user_id,)).fetchall()
    nakit = {r["para_birimi"]: r["tutar"] for r in nakit_rows}
    nakit_usd = nakit.get("USD", 0.0)
    nakit_try = nakit.get("TRY", 0.0)
    nakit_usd_tl = nakit_usd * usd_try if usd_try else 0
    genel_toplam_tl = fon_deger + bist_deger + abd_deger_tl + nakit_usd_tl + nakit_try

    return render_template("dashboard.html",
        fon_portfoy=fon_portfoy, bist_portfoy=bist_portfoy, abd_portfoy=abd_portfoy,
        usd_try=usd_try,
        fon_deger=fon_deger, bist_deger=bist_deger,
        abd_deger_usd=abd_deger_usd, abd_deger_tl=abd_deger_tl,
        genel_toplam_tl=genel_toplam_tl, genel_gunluk_tl=genel_gunluk_tl,
        genel_kar_tl=genel_kar_tl,
        fon_kar=fon_kar, fon_kar_net=fon_kar_net, fon_ana_para=fon_ana_para, bist_kar=bist_kar,
        abd_kar_usd=abd_kar_usd, abd_kar_tl=abd_kar_tl,
        nakit_usd=nakit_usd, nakit_try=nakit_try, nakit_usd_tl=nakit_usd_tl,
        abd_gunluk_tl=abd_gunluk_tl,
        hesaplar=hesaplar, hesap_filtre=hesap_filtre,
        fon_aylik=fon_aylik, abd_aylik=abd_aylik, son_fiyat_tarihi=son_fiyat_tarihi, son_log=son_log,
        fon_gunluk_tarihi=fon_gunluk_tarihi, abd_gunluk_tarihi=abd_gunluk_tarihi,
    )

# ── İşlemler ────────────────────────────────────────────────────────────────

@app.route("/islemler")
@login_required
def islemler():
    user_id = session["user_id"]
    filtre = request.args.get("sembol", "")
    tur_filtre = request.args.get("tur", "")
    hesap_filtre = request.args.get("hesap", "")
    alissat_filtre = request.args.get("alissat", "")
    tarih_bas = request.args.get("tarih_bas", "")
    tarih_bit = request.args.get("tarih_bit", "")
    with get_db() as conn:
        hesaplar = [r["ad"] for r in conn.execute("SELECT ad FROM hesaplar WHERE user_id=?", (user_id,)).fetchall()]
        aracilar = [r["ad"] for r in conn.execute("SELECT ad FROM aracilar WHERE user_id=?", (user_id,)).fetchall()]

        conditions = ["user_id=?"]
        params = [user_id]
        if filtre:
            conditions.append("sembol=?")
            params.append(filtre.upper())
        if tur_filtre:
            conditions.append("tur=?")
            params.append(tur_filtre)
        if hesap_filtre:
            conditions.append("hesap=?")
            params.append(hesap_filtre)
        if alissat_filtre:
            conditions.append("alissat=?")
            params.append(alissat_filtre)
        if tarih_bas:
            conditions.append("tarih>=?")
            params.append(tarih_bas)
        if tarih_bit:
            conditions.append("tarih<=?")
            params.append(tarih_bit)

        where = " AND ".join(conditions)
        rows = conn.execute(
            f"SELECT * FROM islemler WHERE {where} ORDER BY tarih DESC", params
        ).fetchall()

        tum = conn.execute(
            "SELECT DISTINCT sembol, tur FROM islemler WHERE user_id=? ORDER BY tur, sembol",
            (user_id,)
        ).fetchall()

    fon_semboller  = [r["sembol"] for r in tum if r["tur"] == "FON"]
    bist_semboller = [r["sembol"] for r in tum if r["tur"] == "BIST"]
    abd_semboller  = [r["sembol"] for r in tum if r["tur"] == "ABD"]

    return render_template("islemler.html",
        islemler=rows, hesaplar=hesaplar, aracilar=aracilar,
        filtre=filtre, tur_filtre=tur_filtre, hesap_filtre=hesap_filtre,
        alissat_filtre=alissat_filtre,
        tarih_bas=tarih_bas, tarih_bit=tarih_bit,
        fon_semboller=fon_semboller,
        bist_semboller=bist_semboller,
        abd_semboller=abd_semboller)

@app.route("/islem-ekle", methods=["POST"])
@login_required
def islem_ekle():
    user_id = session["user_id"]
    sembol = request.form["sembol"].strip().upper()
    tur = request.form["tur"]  # FON veya HISSE
    hesap = request.form["hesap"]
    araciKurum = request.form["araciKurum"]
    alissat = request.form["alissat"]
    adet = float(request.form["adet"].replace(",","."))
    fiyat = float(request.form["fiyat"].replace(",","."))
    komisyon = _komisyon_hesapla(tur)
    tarih = request.form["tarih"]
    tutar = _islem_tutari(adet, fiyat, alissat, komisyon)

    with get_db() as conn:
        conn.execute("""
            INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (user_id, sembol, tur, hesap, araciKurum, alissat, adet, fiyat, tutar, tarih, komisyon))

        # Fiyat geçmişine de ekle (bu tarih için fiyat yoksa)
        conn.execute("""
            INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat)
            VALUES (?,?,?)
        """, (sembol, tarih, fiyat))

    flash(f"{sembol} {alissat} işlemi eklendi.", "success")
    return redirect(url_for("islemler"))

@app.route("/islem-sil/<int:islem_id>")
@login_required
def islem_sil(islem_id):
    user_id = session["user_id"]
    with get_db() as conn:
        conn.execute("DELETE FROM islemler WHERE id=? AND user_id=?", (islem_id, user_id))
    flash("İşlem silindi.", "success")
    return redirect(url_for("islemler"))

@app.route("/islem-duzenle", methods=["POST"])
@login_required
def islem_duzenle():
    user_id = session["user_id"]
    islem_id = request.form["islem_id"]
    sembol = request.form["sembol"].strip().upper()
    tur = request.form["tur"]
    hesap = request.form["hesap"]
    araciKurum = request.form["araciKurum"]
    alissat = request.form["alissat"]
    adet = float(request.form["adet"].replace(",","."))
    fiyat = float(request.form["fiyat"].replace(",","."))
    komisyon = _komisyon_hesapla(tur)
    tarih = request.form["tarih"]
    tutar = _islem_tutari(adet, fiyat, alissat, komisyon)
    with get_db() as conn:
        conn.execute("""
            UPDATE islemler SET sembol=?,tur=?,hesap=?,araciKurum=?,alissat=?,
            adet=?,fiyat=?,tutar=?,tarih=?,komisyon=? WHERE id=? AND user_id=?
        """, (sembol, tur, hesap, araciKurum, alissat, adet, fiyat, tutar, tarih, komisyon, islem_id, user_id))
        conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                     (sembol, tarih, fiyat))
    flash(f"{sembol} işlemi güncellendi.", "success")
    return redirect(url_for("islemler"))


@login_required
def islem_sil(islem_id):
    user_id = session["user_id"]
    with get_db() as conn:
        conn.execute("DELETE FROM islemler WHERE id=? AND user_id=?", (islem_id, user_id))
    flash("İşlem silindi.", "success")
    return redirect(url_for("islemler"))

@app.route("/admin/fon-islemleri-temizle", defaults={"tur": "FON"})
@app.route("/admin/islem-temizle/<tur>")
@login_required
def tur_islemleri_temizle(tur):
    """Seçilen türün (FON veya BIST) tüm işlemlerini ve fiyat geçmişini siler.
    Geri alınamaz: ?onay=evet gerekir, silmeden önce DB yedeği alınır."""
    tur = tur.upper()
    if tur not in ("FON", "BIST"):
        return "geçersiz tür", 400
    if request.args.get("onay") != "evet":
        with get_db() as conn:
            n_islem = conn.execute("SELECT COUNT(*) c FROM islemler WHERE tur=?", (tur,)).fetchone()["c"]
        flash(f"{n_islem} {tur} işlemi silinecek. Onaylamak için adresin sonuna ?onay=evet ekleyin.", "error")
        return redirect(url_for("islemler"))

    import sqlite3
    yedek_yol = f"{DB_PATH}.{tur.lower()}-yedek-{datetime.now(ZoneInfo('Europe/Istanbul')).strftime('%Y%m%d-%H%M%S')}"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(yedek_yol)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()

    with get_db() as conn:
        semboller = {r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE tur=?", (tur,)).fetchall()}
        semboller |= {r["sembol"] for r in conn.execute(
            "SELECT sembol FROM fiyat_takip_ekstra WHERE tur=?", (tur,)).fetchall()}
        # Başka türde de işlem gören aynı kodlu sembolün fiyatına dokunma
        semboller -= {r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE tur<>?", (tur,)).fetchall()}
        n_islem = conn.execute("DELETE FROM islemler WHERE tur=?", (tur,)).rowcount
        n_fiyat = 0
        for s_ in semboller:
            n_fiyat += conn.execute("DELETE FROM fiyat_gecmisi WHERE sembol=?", (s_,)).rowcount
        conn.execute("DELETE FROM fiyat_takip_ekstra WHERE tur=?", (tur,))
    flash(f"✅ {n_islem} {tur} işlemi ve {n_fiyat} fiyat kaydı ({len(semboller)} sembol) silindi. "
          f"Yedek: {yedek_yol}", "success")
    return redirect(url_for("islemler"))

# ── Fiyat Geçmişi ────────────────────────────────────────────────────────────

@app.route("/fiyatlar")
@login_required
def fiyatlar():
    user_id = session["user_id"]

    with get_db() as conn:
        logs = conn.execute(
            "SELECT * FROM price_fetch_log ORDER BY id DESC LIMIT 4").fetchall()

    # Türe göre grupla (işlem geçmişi + manuel eklenenler, manuel gizlenenler hariç)
    tur_map = fiyatlar_takip_sembolleri(user_id)
    fon_sembolleri  = sorted([s for s,t in tur_map.items() if t == "FON"])
    bist_sembolleri = sorted([s for s,t in tur_map.items() if t == "BIST"])
    abd_sembolleri  = sorted([s for s,t in tur_map.items() if t == "ABD"])

    def pivot_yap(semboller):
        if not semboller:
            return [], []
        with get_db() as conn:
            ph = ",".join("?"*len(semboller))
            raw = conn.execute(f"""
                SELECT tarih, sembol, fiyat FROM fiyat_gecmisi
                WHERE sembol IN ({ph}) ORDER BY tarih DESC
            """, semboller).fetchall()
        pivot = {}
        for r in raw:
            pivot.setdefault(r["tarih"], {})[r["sembol"]] = r["fiyat"]
        tarihler = sorted(pivot.keys(), reverse=True)
        tablo = [{"tarih": t, **{s: pivot[t].get(s) for s in semboller}} for t in tarihler]
        return semboller, tablo

    fon_semboller, fon_tablo   = pivot_yap(fon_sembolleri)
    bist_semboller, bist_tablo = pivot_yap(bist_sembolleri)
    abd_semboller, abd_tablo   = pivot_yap(abd_sembolleri)
    tum_semboller = fon_sembolleri + bist_sembolleri + abd_sembolleri

    with get_db() as conn:
        gizli_kod_rows = conn.execute(
            "SELECT sembol FROM fiyat_takip_gizli WHERE user_id=? ORDER BY sembol", (user_id,)).fetchall()
        ekstra_rows = conn.execute(
            "SELECT sembol, tur FROM fiyat_takip_ekstra WHERE user_id=? ORDER BY sembol", (user_id,)).fetchall()
        islem_tur_rows = conn.execute(
            "SELECT DISTINCT sembol, tur FROM islemler WHERE user_id=?", (user_id,)).fetchall()
    islem_tur_map = {r["sembol"]: r["tur"] for r in islem_tur_rows}
    gizli_semboller = [{"sembol": r["sembol"], "tur": islem_tur_map.get(r["sembol"], "?")} for r in gizli_kod_rows]

    return render_template("fiyatlar.html",
        fon_semboller=fon_semboller, fon_tablo=fon_tablo,
        bist_semboller=bist_semboller, bist_tablo=bist_tablo,
        abd_semboller=abd_semboller, abd_tablo=abd_tablo,
        tum_semboller=tum_semboller, logs=logs,
        gizli_semboller=gizli_semboller, ekstra_semboller=ekstra_rows)


@app.route("/fiyatlar/takip-ekle", methods=["POST"])
@login_required
def fiyatlar_takip_ekle():
    """Fiyatlar sayfasına, işlem yapılmamış bir sembolü manuel olarak (sadece
    fiyat takibi için) ekler."""
    user_id = session["user_id"]
    sembol = (request.form.get("sembol") or "").strip().upper()
    tur = (request.form.get("tur") or "").strip().upper()
    if not sembol or tur not in ("FON", "ABD"):
        flash("Sembol ve tür gerekli.", "error")
        return redirect(url_for("fiyatlar"))
    with get_db() as conn:
        conn.execute("""
            INSERT INTO fiyat_takip_ekstra (user_id, sembol, tur) VALUES (?,?,?)
            ON CONFLICT(user_id, sembol) DO UPDATE SET tur=excluded.tur
        """, (user_id, sembol, tur))
        # aynı sembol daha önce gizlenmişse gizlilikten çıkar
        conn.execute("DELETE FROM fiyat_takip_gizli WHERE user_id=? AND sembol=?", (user_id, sembol))
    flash(f"{sembol} takibe eklendi.", "success")
    return redirect(url_for("fiyatlar"))


@app.route("/fiyatlar/takip-kaldir", methods=["POST"])
@login_required
def fiyatlar_takip_kaldir():
    """Bir sembolü Fiyatlar sayfasından kaldırır. İşlem geçmişinde olan bir
    sembolse gizli listesine eklenir (geçmiş silinmez, sadece bu sayfada
    gösterilmez/güncellenmez); sadece manuel eklenmişse doğrudan silinir."""
    user_id = session["user_id"]
    sembol = (request.form.get("sembol") or "").strip().upper()
    if not sembol:
        return redirect(url_for("fiyatlar"))
    with get_db() as conn:
        conn.execute("DELETE FROM fiyat_takip_ekstra WHERE user_id=? AND sembol=?", (user_id, sembol))
        var_mi_islemde = conn.execute(
            "SELECT 1 FROM islemler WHERE user_id=? AND sembol=? LIMIT 1", (user_id, sembol)).fetchone()
        if var_mi_islemde:
            conn.execute("INSERT OR IGNORE INTO fiyat_takip_gizli (user_id, sembol) VALUES (?,?)",
                         (user_id, sembol))
    flash(f"{sembol} bu sayfadan kaldırıldı.", "success")
    return redirect(url_for("fiyatlar"))

@app.route("/fiyatlar/tarih-sil", methods=["POST"])
@login_required
def fiyatlar_tarih_sil():
    """Fiyat Geçmişi tablosunda bir tarih satırını komple siler — o tarihteki
    o sekmenin (Yatırım Fonları/BIST/ABD) tüm sembollerine ait fiyat_gecmisi
    kayıtlarını kaldırır."""
    tarih = (request.form.get("tarih") or "").strip()
    semboller_str = request.form.get("semboller", "")
    semboller = [s.strip().upper() for s in semboller_str.split(",") if s.strip()]
    if not tarih or not semboller:
        flash("Geçersiz istek: tarih veya sembol eksik.", "error")
        return redirect(url_for("fiyatlar"))
    with get_db() as conn:
        placeholders = ",".join("?" for _ in semboller)
        cur = conn.execute(
            f"DELETE FROM fiyat_gecmisi WHERE tarih=? AND sembol IN ({placeholders})",
            (tarih, *semboller)
        )
        silinen = cur.rowcount
    flash(f"🗑️ {tarih} tarihli {silinen} fiyat kaydı silindi.", "success")
    return redirect(url_for("fiyatlar"))

@app.route("/fiyat-ekle", methods=["POST"])
@login_required
def fiyat_ekle():
    sembol = request.form["sembol"].strip().upper()
    tarih = request.form["tarih"]
    fiyat = float(request.form["fiyat"].replace(",","."))
    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat)
            VALUES (?,?,?)
        """, (sembol, tarih, fiyat))
    flash(f"{sembol} fiyatı güncellendi.", "success")
    return redirect(url_for("fiyatlar"))

@app.route("/fiyat-guncelle", methods=["POST"])
@login_required
def fiyat_guncelle():
    """FON, BIST ve ABD fiyatlarını güncelle."""
    import requests as req
    from price_fetcher import fetch_fon_fiyatlari

    tur_map_islem = fiyatlar_takip_sembolleri(session["user_id"])
    tum = [{"sembol": s, "tur": t} for s, t in tur_map_islem.items()]

    fon_sembolleri  = [r["sembol"] for r in tum if r["tur"] == "FON"]
    bist_sembolleri = [r["sembol"] for r in tum if r["tur"] == "BIST"]
    abd_sembolleri  = [r["sembol"] for r in tum if r["tur"] == "ABD"]

    bugun_str = str(bugun())
    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    basarili = 0
    hatalar = []

    # FON → TEFAS
    if fon_sembolleri:
        fon_prices, _ = fetch_fon_fiyatlari(fon_sembolleri)
        for sembol, fiyat in fon_prices.items():
            with get_db() as conn:
                conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                             (sembol, bugun_str, fiyat))
            basarili += 1
        eksik = [s for s in fon_sembolleri if s not in fon_prices]
        if eksik:
            hatalar.append(f"FON alınamadı: {','.join(eksik)}")

    # BIST + ABD → Yahoo Finance
    def yahoo_fiyat(sembol, tur):
        from price_fetcher import _BIST_TV_ALIAS
        yahoo_s = f"{_BIST_TV_ALIAS.get(sembol, sembol)}.IS" if tur == "BIST" else sembol
        try:
            r = req.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_s}?interval=1d&range=2d",
                headers={"User-Agent": "Mozilla/5.0"}, timeout=10
            )
            if r.status_code == 200:
                closes = r.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
                for c in reversed(closes):
                    if c is not None:
                        return round(float(c), 4)
        except Exception:
            pass
        return None

    from price_fetcher import fetch_bist_tradingview
    bist_tv = fetch_bist_tradingview(bist_sembolleri)
    for sembol in bist_sembolleri + abd_sembolleri:
        tur = "BIST" if sembol in bist_sembolleri else "ABD"
        fiyat = bist_tv.get(sembol) if tur == "BIST" else None
        if fiyat is None:
            fiyat = yahoo_fiyat(sembol, tur)
        if fiyat:
            with get_db() as conn:
                conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                             (sembol, bugun_str, fiyat))
            basarili += 1
        else:
            hatalar.append(sembol)

    with get_db() as conn:
        conn.execute("INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
                     (simdi, "Güncelleme",
                      f"{basarili} fiyat güncellendi. " + (f"Hata: {','.join(hatalar)}" if hatalar else "")))

    if hatalar:
        flash(f"✅ {basarili} fiyat güncellendi. ⚠️ Alınamayan: {', '.join(hatalar)}", "error")
    else:
        flash(f"✅ {basarili} fiyat güncellendi.", "success")
    return redirect(url_for("fiyatlar"))

# ── Ayarlar ──────────────────────────────────────────────────────────────────

PIYASA_KART_META = {
    "XAUSD":     {"ikon": "🟡", "birim": "$", "ondalik": 2},
    "IAU":       {"ikon": "🪙", "birim": "$", "ondalik": 2},
    "GRAMALTIN": {"ikon": "✨", "birim": "₺", "ondalik": 2},
    "XAGUSD":    {"ikon": "⚪", "birim": "$", "ondalik": 2},
    "ALTINS1":   {"ikon": "📜", "birim": "₺", "ondalik": 2},
    "BIST100":   {"ikon": "📈", "birim": "",  "ondalik": 2},
    "USD":       {"ikon": "💵", "birim": "₺", "ondalik": 4},
    "EUR":       {"ikon": "💶", "birim": "₺", "ondalik": 4},
    "PETROL":    {"ikon": "🛢️", "birim": "$", "ondalik": 2},
}
PIYASA_VARSAYILAN_SIRA = ["XAUSD", "IAU", "GRAMALTIN", "XAGUSD", "ALTINS1", "USD", "EUR", "PETROL", "MAKAS"]

# Kart tıklandığında açılacak TradingView grafik sayfaları.
PIYASA_TV_URL = {
    "XAUSD":     "https://www.tradingview.com/symbols/XAUUSD/",
    "IAU":       "https://www.tradingview.com/symbols/IAU/",
    "GRAMALTIN": "https://www.tradingview.com/symbols/XAUTRYG/",
    "XAGUSD":    "https://www.tradingview.com/symbols/XAGUSD/",
    "ALTINS1":   "https://www.tradingview.com/symbols/BIST-ALTIN/",
    "BIST100":   "https://www.tradingview.com/symbols/BIST-XU100/",
    "USD":       "https://www.tradingview.com/symbols/USDTRY/",
    "EUR":       "https://www.tradingview.com/symbols/EURTRY/",
    "PETROL":    "https://www.tradingview.com/symbols/ICEEUR-BRN1!/",
    # MAKAS gerçek bir enstrüman değil (hesaplanan bir oran), TradingView linki yok.
}


def piyasa_kartlarini_olustur(veriler, user_id):
    """Fiyat verilerini kullanıcının kaydettiği sıraya göre kart listesine çevirir."""
    with get_db() as conn:
        satirlar = conn.execute(
            "SELECT kart_kod FROM piyasa_kart_sira WHERE user_id=? ORDER BY sira", (user_id,)
        ).fetchall()
    kayitli_sira = [r["kart_kod"] for r in satirlar]
    sira = kayitli_sira + [k for k in PIYASA_VARSAYILAN_SIRA if k not in kayitli_sira]

    kartlar = []
    for kod in sira:
        if kod == "BIST100":  # kaldırıldı (kayıtlı eski sıralamalarda kalmış olabilir)
            continue
        if kod == "MAKAS":
            makas = veriler.get("MAKAS")
            if not makas:
                continue
            renk = "pos" if makas["deger"] >= 0 else "neg"
            ok = "▲" if makas["deger"] >= 0 else "▼"
            kartlar.append({
                "kod": "MAKAS",
                "ikon": "🧮",
                "baslik": "Sertifika Makası (ALTIN.S1 × 100 vs Gram Altın)",
                "deger_str": f"{ok} {makas['deger']:+.2f}%",
                "degisim": None,
                "renk": renk,
                "alt_metin": f"₺{makas['gram_altin']:.2f} → ₺{makas['sertifika_gram']:.2f}".replace(".", ","),
                "tv_url": None,
            })
            continue
        veri = veriler.get(kod)
        if not veri:
            continue
        meta = PIYASA_KART_META.get(kod, {"ikon": "📊", "birim": "", "ondalik": 2})
        if meta["birim"] == "$":
            deger_str = f"${veri['fiyat']:.{meta['ondalik']}f}"
        else:
            ham = f"{veri['fiyat']:,.{meta['ondalik']}f}".replace(",", "X").replace(".", ",").replace("X", ".")
            deger_str = f"{meta['birim']}{ham}"
        kartlar.append({
            "kod": kod,
            "ikon": meta["ikon"],
            "baslik": veri.get("ad", kod),
            "deger_str": deger_str,
            "degisim": veri.get("degisim"),
            "renk": None,
            "alt_metin": None,
            "tv_url": PIYASA_TV_URL.get(kod),
        })
    return kartlar


@app.route("/piyasalar")
@login_required
def piyasalar():
    veriler = fetch_piyasa_verileri()
    kartlar = piyasa_kartlarini_olustur(veriler, session["user_id"])
    yanit = make_response(render_template("piyasalar.html", veriler=veriler, kartlar=kartlar))
    # Bu sayfa her girişte taze veriyle gelsin — tarayıcı/bfcache eski fiyatları göstermesin.
    yanit.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    yanit.headers["Pragma"] = "no-cache"
    return yanit


@app.route("/piyasalar/sira-kaydet", methods=["POST"])
@login_required
def piyasalar_sira_kaydet():
    """Kullanıcının sürükle-bırak veya ok tuşlarıyla belirlediği kart sırasını kaydeder.
    Body: {"sira": ["XAUSD", "IAU", ...]} — listedeki index sıra numarası olur."""
    veri = request.json or {}
    sira_listesi = veri.get("sira")
    if not isinstance(sira_listesi, list) or not sira_listesi:
        return jsonify({"basarili": False, "hata": "Geçersiz sıra listesi."}), 400

    user_id = session["user_id"]
    with get_db() as conn:
        for i, kart_kod in enumerate(sira_listesi):
            kart_kod = (kart_kod or "").strip().upper()
            if not kart_kod:
                continue
            conn.execute(
                "INSERT INTO piyasa_kart_sira (user_id, kart_kod, sira) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, kart_kod) DO UPDATE SET sira=excluded.sira",
                (user_id, kart_kod, i),
            )
    return jsonify({"basarili": True})


@app.route("/cron/log-debug")
def cron_log_debug():
    """Geçici tanılama uç noktası: cron'ların (genel + ABD) gerçekten çalışıp
    çalışmadığını ve son fiyat_gecmisi kayıtlarını login gerektirmeden görmek için.
    CRON_KEY ile korunur."""
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    with get_db() as conn:
        loglar = conn.execute(
            "SELECT tarih, sonuc, detay FROM price_fetch_log ORDER BY id DESC LIMIT 10"
        ).fetchall()
        abd_semboller = conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE tur='ABD'"
        ).fetchall()
        abd_son_fiyatlar = conn.execute("""
            SELECT sembol, MAX(tarih) as son_tarih, fiyat
            FROM fiyat_gecmisi
            WHERE sembol IN (SELECT DISTINCT sembol FROM islemler WHERE tur='ABD')
            GROUP BY sembol
            ORDER BY sembol
        """).fetchall()

    return jsonify({
        "sunucu_saati_tr": datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S"),
        "abd_sembolleri": [r["sembol"] for r in abd_semboller],
        "abd_son_fiyat_tarihleri": [dict(r) for r in abd_son_fiyatlar],
        "son_loglar": [dict(r) for r in loglar],
    })


@app.route("/piyasalar/tv-debug")
def piyasalar_tv_debug():
    """Geçici tanılama uç noktası: TradingView scanner API çağrılarının her screener
    grubu için ham HTTP durumunu ve yanıtını tek tek görmek için (fiyatlar TradingView
    sitesiyle tutmadığında hangi grubun başarısız olup Yahoo/Milliyet'e düştüğünü
    bulmak amacıyla). CRON_KEY ile korunur (login gerektirmez, ben de kontrol
    edebileyim diye)."""
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    from price_fetcher import _TV_KAYNAK
    import requests as _req
    gruplar = {}
    for kod, (screener, ticker, ad) in _TV_KAYNAK.items():
        gruplar.setdefault(screener, []).append(ticker)

    sonuc = {}
    for screener, tickerlar in gruplar.items():
        try:
            r = _req.post(
                f"https://scanner.tradingview.com/{screener}/scan",
                json={"symbols": {"tickers": tickerlar, "query": {"types": []}}, "columns": ["close", "change"]},
                headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"},
                timeout=8,
            )
            sonuc[screener] = {
                "tickerlar": tickerlar,
                "http_status": r.status_code,
                "yanit_ilk_800": r.text[:800],
            }
        except Exception as e:
            sonuc[screener] = {"tickerlar": tickerlar, "istek_hata": str(e)}

    # Altın Ons (XAUSD) zinciri: Yahoo → Milliyet → TradingView, hangisinden geldiği net görülsün.
    from price_fetcher import _yahoo_chart_fiyat, fetch_milliyet_altin, fetch_piyasa_verileri_tradingview
    import time as _time
    tv_xausd = None
    try:
        veriler_tv = fetch_piyasa_verileri_tradingview()
        tv_xausd = veriler_tv.get("XAUSD")
    except Exception as e:
        tv_xausd = {"hata": str(e)}
    try:
        yahoo_fiyat, yahoo_degisim = _yahoo_chart_fiyat("GC=F")
    except Exception as e:
        yahoo_fiyat, yahoo_degisim = None, f"hata:{e}"
    try:
        milliyet_ons = fetch_milliyet_altin().get("ONS_ALTIN")
    except Exception as e:
        milliyet_ons = {"hata": str(e)}
    sonuc["xausd_zincir"] = {
        "sunucu_saati_utc": _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime()),
        "1_yahoo_GC=F": {"fiyat": yahoo_fiyat, "degisim": yahoo_degisim},
        "2_milliyet_ONS_ALTIN": milliyet_ons,
        "3_tradingview_XAUSD": tv_xausd,
        "nihai_secilen": fetch_piyasa_verileri().get("XAUSD"),
    }

    return jsonify(sonuc)


@app.route("/piyasalar/debug")
@login_required
def piyasalar_debug():
    bilgi = {}
    try:
        bilgi["milliyet_altin_parsed"] = fetch_milliyet_altin()
    except Exception as e:
        bilgi["milliyet_altin_parsed_hata"] = str(e)
    try:
        bilgi["altin_s1_milliyet_hisse"] = fetch_altin_s1_milliyet()
        bilgi["altin_s1_doviz"] = fetch_altin_s1_doviz()
    except Exception as e:
        bilgi["altin_s1_hata"] = str(e)
    try:
        from price_fetcher import fetch_piyasa_verileri_tradingview
        bilgi["tradingview_parsed"] = fetch_piyasa_verileri_tradingview()
    except Exception as e:
        bilgi["tradingview_hata"] = str(e)
    try:
        bilgi["piyasalar_sonuc"] = fetch_piyasa_verileri()
    except Exception as e:
        bilgi["piyasalar_sonuc_hata"] = str(e)
    return jsonify(bilgi)


@app.route("/ayarlar", methods=["GET","POST"])
@login_required
def ayarlar():
    user_id = session["user_id"]
    if request.method == "POST":
        action = request.form.get("action")
        if action == "hesap_ekle":
            ad = request.form["hesap_ad"].strip()
            if ad:
                with get_db() as conn:
                    conn.execute("INSERT INTO hesaplar (user_id,ad) VALUES (?,?)", (user_id, ad))
        elif action == "hesap_sil":
            hid = request.form["hesap_id"]
            with get_db() as conn:
                conn.execute("DELETE FROM hesaplar WHERE id=? AND user_id=?", (hid, user_id))
        elif action == "aracilar_ekle":
            ad = request.form["aracilar_ad"].strip()
            if ad:
                with get_db() as conn:
                    conn.execute("INSERT INTO aracilar (user_id,ad) VALUES (?,?)", (user_id, ad))
        elif action == "aracilar_sil":
            aid = request.form["aracilar_id"]
            with get_db() as conn:
                conn.execute("DELETE FROM aracilar WHERE id=? AND user_id=?", (aid, user_id))
        elif action == "nakit_guncelle":
            with get_db() as conn:
                _ar = conn.execute("SELECT id, ad FROM aracilar WHERE user_id=?", (user_id,)).fetchall()
            for a in _ar:
                for pb in ["USD", "TRY"]:
                    tutar_str = request.form.get(f"nakit_{a['id']}_{pb}", "0").replace(",", ".").strip()
                    try:
                        tutar = float(tutar_str)
                    except ValueError:
                        tutar = 0.0
                    with get_db() as conn:
                        conn.execute("""
                            INSERT INTO nakit_bakiye (user_id, para_birimi, araciKurum, tutar)
                            VALUES (?,?,?,?)
                            ON CONFLICT(user_id, para_birimi, araciKurum) DO UPDATE SET tutar=excluded.tutar
                        """, (user_id, pb, a["ad"], tutar))
            flash("Nakit bakiyeler güncellendi.", "success")
        elif action == "fon_vergi_durum_degistir":
            kod = request.form.get("fon_kodu", "").strip().upper()
            yeni_durum = request.form.get("yeni_durum", "")
            if kod:
                with get_db() as conn:
                    if yeni_durum == "vergisiz":
                        conn.execute("INSERT OR IGNORE INTO fon_vergi_durumu (fon_kod) VALUES (?)", (kod,))
                    else:
                        conn.execute("DELETE FROM fon_vergi_durumu WHERE fon_kod=?", (kod,))
        elif action == "fon_vergi_ekle":
            kod = request.form.get("fon_vergi_kodu", "").strip().upper()
            if kod:
                with get_db() as conn:
                    conn.execute("INSERT OR IGNORE INTO fon_vergi_durumu (fon_kod) VALUES (?)", (kod,))
                flash(f"{kod} stopajsız fon olarak işaretlendi.", "success")
        elif action == "sifre":
            eski = request.form.get("eski_sifre","")
            yeni = request.form.get("yeni_sifre","")
            if not eski or not yeni:
                flash("Şifre alanları boş bırakılamaz.", "error")
            elif len(yeni) < 6:
                flash("Yeni şifre en az 6 karakter olmalı.", "error")
            else:
                with get_db() as conn:
                    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
                if user["password_hash"] == hash_pw(eski):
                    with get_db() as conn:
                        conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                                     (hash_pw(yeni), user_id))
                    flash("Şifre güncellendi.", "success")
                else:
                    flash("Eski şifre hatalı.", "error")
        return redirect(url_for("ayarlar"))

    with get_db() as conn:
        # Tekrarlı kayıtları temizle, sadece unique olanları tut
        conn.execute("""
            DELETE FROM hesaplar WHERE id NOT IN (
                SELECT MIN(id) FROM hesaplar WHERE user_id=? GROUP BY ad
            ) AND user_id=?
        """, (user_id, user_id))
        conn.execute("""
            DELETE FROM aracilar WHERE id NOT IN (
                SELECT MIN(id) FROM aracilar WHERE user_id=? GROUP BY ad
            ) AND user_id=?
        """, (user_id, user_id))
        hesaplar = conn.execute("SELECT * FROM hesaplar WHERE user_id=? ORDER BY ad", (user_id,)).fetchall()
        aracilar = conn.execute("SELECT * FROM aracilar WHERE user_id=? ORDER BY ad", (user_id,)).fetchall()

    with get_db() as conn:
        nakit_rows = conn.execute("SELECT para_birimi, SUM(tutar) AS tutar FROM nakit_bakiye WHERE user_id=? GROUP BY para_birimi", (user_id,)).fetchall()
    nakit = {r["para_birimi"]: r["tutar"] for r in nakit_rows}

    with get_db() as conn:
        bilinen_fonlar = conn.execute("""
            SELECT DISTINCT sembol as kod FROM islemler WHERE user_id=? AND tur='FON'
            UNION SELECT DISTINCT fon_kod as kod FROM fon_kompozisyon
            UNION SELECT fon_kod as kod FROM fon_vergi_durumu
            ORDER BY kod
        """, (user_id,)).fetchall()
    vergisiz_set = fon_vergisiz_kodlari()
    fon_vergi_listesi = [{"kod": r["kod"], "vergisiz": r["kod"] in vergisiz_set} for r in bilinen_fonlar]

    nakit_detay = {}
    with get_db() as conn:
        for r in conn.execute("SELECT araciKurum, para_birimi, tutar FROM nakit_bakiye WHERE user_id=?", (user_id,)).fetchall():
            nakit_detay.setdefault(r["araciKurum"], {})[r["para_birimi"]] = r["tutar"]
    return render_template("ayarlar.html", hesaplar=hesaplar, aracilar=aracilar, nakit=nakit, nakit_detay=nakit_detay,
                            fon_vergi_listesi=fon_vergi_listesi)

# ── API ──────────────────────────────────────────────────────────────────────

@app.route("/api/bulk-import", methods=["POST"])
@login_required
def bulk_import():
    """Excel'den toplu işlem yükleme — JSON body bekler."""
    import os
    key = request.json.get("key","")
    if key != os.environ.get("IMPORT_KEY",""):
        return jsonify({"error": "yetkisiz"}), 403

    user_id = request.json.get("user_id", session["user_id"])
    islemler = request.json.get("islemler", [])

    # Önce mevcut excel işlemlerini temizle (manuel girilen ZPX30 vs kalır)
    with get_db() as conn:
        conn.execute("DELETE FROM islemler WHERE user_id=? AND tur='FON'", (user_id,))

    eklenen = 0
    with get_db() as conn:
        for i in islemler:
            tutar = i["adet"] * i["fiyat"]
            conn.execute("""
                INSERT INTO islemler
                (user_id, sembol, tur, hesap, araciKurum, alissat, adet, fiyat, tutar, tarih)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (user_id, i["sembol"], "FON", i["hesap"], i["araciKurum"],
                  i["alissat"], i["adet"], i["fiyat"], tutar, i["tarih"]))
            # Fiyat geçmişine de ekle
            conn.execute("""
                INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat)
                VALUES (?,?,?)
            """, (i["sembol"], i["tarih"], i["fiyat"]))
            # Hesap ve aracı otomatik oluştur
            conn.execute("INSERT OR IGNORE INTO hesaplar (user_id, ad) VALUES (?,?)",
                         (user_id, i["hesap"]))
            conn.execute("INSERT OR IGNORE INTO aracilar (user_id, ad) VALUES (?,?)",
                         (user_id, i["araciKurum"]))
            eklenen += 1

    return jsonify({"ok": True, "eklenen": eklenen})

@app.route("/import-excel", methods=["GET","POST"])
@login_required
def import_excel():
    """Tek tıkla Excel işlemlerini yükle."""
    import os
    IMPORT_KEY = os.environ.get("IMPORT_KEY","")

    excel_islemler = [
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Alış","adet":230972.0,"fiyat":2.16834,"tarih":"2025-10-30"},
        {"sembol":"PRY","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Alış","adet":225687.0,"fiyat":2.171141,"tarih":"2025-10-31"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Alış","adet":287867.0,"fiyat":2.171141,"tarih":"2025-10-31"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":2012766.0,"fiyat":2.171141,"tarih":"2025-10-31"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Alış","adet":458221.0,"fiyat":2.182357,"tarih":"2025-11-04"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Alış","adet":306472.0,"fiyat":2.185182,"tarih":"2025-11-05"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":2012766.0,"fiyat":2.204968,"tarih":"2025-11-12"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Alış","adet":662037.0,"fiyat":1.508628,"tarih":"2025-11-13"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":1605417.0,"fiyat":1.510512,"tarih":"2025-11-14"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Alış","adet":662.0,"fiyat":1.510512,"tarih":"2025-11-14"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":35016.0,"fiyat":1.713539,"tarih":"2026-02-17"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":738829.0,"fiyat":1.827211,"tarih":"2026-04-09"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Satış","adet":662699.0,"fiyat":1.839223,"tarih":"2026-04-14"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Midas","alissat":"Satış","adet":1283532.0,"fiyat":2.684218,"tarih":"2026-04-14"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":814264.0,"fiyat":1.842151,"tarih":"2026-04-15"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":1524885.0,"fiyat":2.688726,"tarih":"2026-04-15"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":54283.0,"fiyat":1.842151,"tarih":"2026-04-15"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":184243.0,"fiyat":2.713819,"tarih":"2026-04-22"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":268940.0,"fiyat":1.859155,"tarih":"2026-04-22"},
        {"sembol":"PRY","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Satış","adet":36849.0,"fiyat":2.713819,"tarih":"2026-04-22"},
        {"sembol":"TLY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":98.0,"fiyat":5216.385597,"tarih":"2026-04-28"},
        {"sembol":"PHE","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":175068.0,"fiyat":2.856028,"tarih":"2026-04-28"},
        {"sembol":"TLY","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Alış","adet":9.0,"fiyat":5216.385597,"tarih":"2026-04-28"},
        {"sembol":"PHE","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Alış","adet":17506.0,"fiyat":2.856028,"tarih":"2026-04-28"},
        {"sembol":"TP2","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":253020.0,"fiyat":1.976129,"tarih":"2026-06-09"},
        {"sembol":"PRY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":173395.0,"fiyat":2.883597,"tarih":"2026-06-09"},
        {"sembol":"PRY","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Satış","adet":34679.0,"fiyat":2.883597,"tarih":"2026-06-09"},
        {"sembol":"PHE","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Alış","adet":30367.0,"fiyat":3.292996,"tarih":"2026-06-11"},
        {"sembol":"PHE","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":182204.0,"fiyat":3.292996,"tarih":"2026-06-11"},
        {"sembol":"TLY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Alış","adet":57.0,"fiyat":6063.543833,"tarih":"2026-06-11"},
        {"sembol":"TLY","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":155.0,"fiyat":6523.1441,"tarih":"2026-06-16"},
        {"sembol":"PHE","hesap":"Murat","araciKurum":"Murat Denizbank","alissat":"Satış","adet":357272.0,"fiyat":3.49162,"tarih":"2026-06-16"},
        {"sembol":"PHE","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Satış","adet":47873.0,"fiyat":3.49162,"tarih":"2026-06-16"},
        {"sembol":"TLY","hesap":"Berrin","araciKurum":"Berrin Denizbank","alissat":"Satış","adet":9.0,"fiyat":6523.1441,"tarih":"2026-06-17"},
    ]

    if request.method == "POST":
        key = request.form.get("key","")
        if not IMPORT_KEY or key != IMPORT_KEY:
            flash("Import key hatalı.", "error")
            return redirect(url_for("import_excel"))

        user_id = session["user_id"]
        with get_db() as conn:
            conn.execute("DELETE FROM islemler WHERE user_id=? AND tur='FON'", (user_id,))

        eklenen = 0
        with get_db() as conn:
            for i in excel_islemler:
                tutar = i["adet"] * i["fiyat"]
                conn.execute("""
                    INSERT INTO islemler
                    (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                """, (user_id, i["sembol"], "FON", i["hesap"], i["araciKurum"],
                      i["alissat"], i["adet"], i["fiyat"], tutar, i["tarih"]))
                conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                             (i["sembol"], i["tarih"], i["fiyat"]))
                conn.execute("INSERT OR IGNORE INTO hesaplar (user_id,ad) VALUES (?,?)",
                             (user_id, i["hesap"]))
                conn.execute("INSERT OR IGNORE INTO aracilar (user_id,ad) VALUES (?,?)",
                             (user_id, i["araciKurum"]))
                eklenen += 1

        flash(f"✅ {eklenen} işlem başarıyla yüklendi!", "success")
        return redirect(url_for("islemler"))

    return render_template("import_excel.html", count=len(excel_islemler))


@app.route("/fiyat-backfill-debug")
@login_required
def fiyat_backfill_debug():
    """Backfill'i senkron çalıştır, sonucu ekranda göster."""
    from price_fetcher import fetch_tefas_fon
    from datetime import date, timedelta
    import time as time_mod

    user_id = session["user_id"]
    with get_db() as conn:
        fon_sembolleri = [r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE user_id=? AND tur='FON'",
            (user_id,)).fetchall()]

    bugun_d = date.today()
    baslangic = bugun_d - timedelta(days=10)  # Sadece son 10 gün test

    with get_db() as conn:
        mevcut = set()
        for r in conn.execute(
            "SELECT sembol, tarih FROM fiyat_gecmisi WHERE sembol IN ({})".format(
                ",".join("?"*len(fon_sembolleri))), fon_sembolleri).fetchall():
            mevcut.add((r["sembol"], r["tarih"]))

    eksikler = {}
    gun = baslangic
    while gun <= bugun_d:
        if gun.weekday() < 5:
            tarih_str = str(gun)
            for s in fon_sembolleri:
                if (s, tarih_str) not in mevcut:
                    eksikler.setdefault(tarih_str, []).append(s)
        gun += timedelta(days=1)

    log = [f"Fonlar: {fon_sembolleri}"]
    log.append(f"Eksik kombinasyon: {sum(len(v) for v in eksikler.values())} ({len(eksikler)} gün)")

    for tarih_str, semboller in sorted(eksikler.items()):
        hedef = date.fromisoformat(tarih_str)
        for sembol in semboller:
            try:
                fiyat = fetch_tefas_fon(sembol, hedef)
                if fiyat:
                    with get_db() as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                            (sembol, tarih_str, fiyat))
                    log.append(f"✅ {sembol} {tarih_str}: {fiyat}")
                else:
                    log.append(f"⚠️ {sembol} {tarih_str}: veri yok (tatil?)")
            except Exception as e:
                log.append(f"❌ {sembol} {tarih_str}: HATA: {e}")
            time_mod.sleep(1)

    return "<pre style='background:#111;color:#eee;padding:1rem'>" + "\n".join(log) + "</pre>"


@app.route("/fiyat-backfill", methods=["POST"])
@login_required
def fiyat_backfill():
    """Kullanıcının seçtiği tarih aralığındaki fiyatları toplu çek."""
    from price_fetcher import fetch_fon_aralik
    from datetime import date

    user_id = session["user_id"]
    with get_db() as conn:
        fon_sembolleri = list(set(r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE user_id=? AND tur=\'FON\'",
            (user_id,)).fetchall()))

    if not fon_sembolleri:
        flash("Hiç fon işlemi bulunamadı.", "error")
        return redirect(url_for("fiyatlar"))

    # Tarih aralığı
    baslangic_str = request.form.get("baslangic","")
    bitis_str = request.form.get("bitis","")
    try:
        baslangic = date.fromisoformat(baslangic_str)
        bitis = date.fromisoformat(bitis_str)
    except Exception:
        from datetime import timedelta
        bitis = date.today()
        baslangic = bitis - timedelta(days=30)

    if baslangic > bitis:
        baslangic, bitis = bitis, baslangic

    gun_sayisi = (bitis - baslangic).days + 1

    # Toplu çek
    tum_veriler = fetch_fon_aralik(fon_sembolleri, baslangic, bitis)

    eklenen = 0
    for (sembol, tarih_str), fiyat in tum_veriler.items():
        with get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                (sembol, tarih_str, fiyat))
        eklenen += 1

    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.execute("INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
                     (simdi, "Backfill-TEFAS",
                      f"{eklenen} fiyat ({baslangic_str} → {bitis_str}, {len(fon_sembolleri)} fon)"))

    flash(f"✅ {eklenen} fiyat güncellendi ({baslangic_str} → {bitis_str}).", "success")
    return redirect(url_for("fiyatlar"))


    bugun_d = date.today()
    baslangic = bugun_d - timedelta(days=60)

    flash(f"⏳ {len(fon_sembolleri)} fon için 60 günlük veri çekiliyor... Lütfen bekleyin.", "success")

    # Toplu çek
    tum_veriler = fetch_fon_aralik(fon_sembolleri, baslangic, bugun_d)

    eklenen = 0
    for (sembol, tarih_str), fiyat in tum_veriler.items():
        with get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                (sembol, tarih_str, fiyat))
        eklenen += 1

    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.execute("INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
                     (simdi, "Backfill-TEFAS",
                      f"{eklenen} fiyat dolduruldu (60 gun, {len(fon_sembolleri)} fon)"))

    flash(f"✅ {eklenen} fiyat güncellendi.", "success")
    return redirect(url_for("fiyatlar"))


@app.route("/import-fiyatlar", methods=["GET","POST"])
@login_required
def import_fiyatlar():
    """Excel'den fiyat geçmişini yükle."""
    import os
    IMPORT_KEY = os.environ.get("IMPORT_KEY","")

    excel_fiyatlar = [
        {"sembol":"PHE","tarih":"2025-11-10","fiyat":1.286225},
        {"sembol":"PRY","tarih":"2025-11-10","fiyat":2.199214},
        {"sembol":"TLY","tarih":"2025-11-10","fiyat":2494.924695},
        {"sembol":"TP2","tarih":"2025-11-10","fiyat":1.502571},
        {"sembol":"PHE","tarih":"2025-11-11","fiyat":1.277979},
        {"sembol":"PRY","tarih":"2025-11-11","fiyat":2.202102},
        {"sembol":"TLY","tarih":"2025-11-11","fiyat":2584.982327},
        {"sembol":"TP2","tarih":"2025-11-11","fiyat":1.504759},
        {"sembol":"PHE","tarih":"2025-11-12","fiyat":1.253117},
        {"sembol":"PRY","tarih":"2025-11-12","fiyat":2.204968},
        {"sembol":"TLY","tarih":"2025-11-12","fiyat":2588.952371},
        {"sembol":"TP2","tarih":"2025-11-12","fiyat":1.50669},
        {"sembol":"PHE","tarih":"2025-11-13","fiyat":1.27107},
        {"sembol":"PRY","tarih":"2025-11-13","fiyat":2.207714},
        {"sembol":"TLY","tarih":"2025-11-13","fiyat":2607.620273},
        {"sembol":"TP2","tarih":"2025-11-13","fiyat":1.508628},
        {"sembol":"PHE","tarih":"2025-11-14","fiyat":1.28554},
        {"sembol":"PRY","tarih":"2025-11-14","fiyat":2.210515},
        {"sembol":"TLY","tarih":"2025-11-14","fiyat":2604.424081},
        {"sembol":"TP2","tarih":"2025-11-14","fiyat":1.510512},
        {"sembol":"PHE","tarih":"2025-11-17","fiyat":1.316465},
        {"sembol":"PRY","tarih":"2025-11-17","fiyat":2.219069},
        {"sembol":"TLY","tarih":"2025-11-17","fiyat":2622.992679},
        {"sembol":"TP2","tarih":"2025-11-17","fiyat":1.516315},
        {"sembol":"PHE","tarih":"2025-11-18","fiyat":1.32859},
        {"sembol":"PRY","tarih":"2025-11-18","fiyat":2.222019},
        {"sembol":"TLY","tarih":"2025-11-18","fiyat":2616.579127},
        {"sembol":"TP2","tarih":"2025-11-18","fiyat":1.518429},
        {"sembol":"PHE","tarih":"2025-11-19","fiyat":1.334587},
        {"sembol":"PRY","tarih":"2025-11-19","fiyat":2.224891},
        {"sembol":"TLY","tarih":"2025-11-19","fiyat":2646.246782},
        {"sembol":"TP2","tarih":"2025-11-19","fiyat":1.520401},
        {"sembol":"PHE","tarih":"2025-11-20","fiyat":1.343687},
        {"sembol":"PRY","tarih":"2025-11-20","fiyat":2.227676},
        {"sembol":"TLY","tarih":"2025-11-20","fiyat":2649.287334},
        {"sembol":"TP2","tarih":"2025-11-20","fiyat":1.522408},
        {"sembol":"PHE","tarih":"2025-11-21","fiyat":1.357948},
        {"sembol":"PRY","tarih":"2025-11-21","fiyat":2.230589},
        {"sembol":"TLY","tarih":"2025-11-21","fiyat":2681.58796},
        {"sembol":"TP2","tarih":"2025-11-21","fiyat":1.524529},
        {"sembol":"PHE","tarih":"2025-11-24","fiyat":1.373012},
        {"sembol":"PRY","tarih":"2025-11-24","fiyat":2.239292},
        {"sembol":"TLY","tarih":"2025-11-24","fiyat":2698.902726},
        {"sembol":"TP2","tarih":"2025-11-24","fiyat":1.53067},
        {"sembol":"PHE","tarih":"2025-11-25","fiyat":1.381065},
        {"sembol":"PRY","tarih":"2025-11-25","fiyat":2.242458},
        {"sembol":"TLY","tarih":"2025-11-25","fiyat":2745.91243},
        {"sembol":"TP2","tarih":"2025-11-25","fiyat":1.532888},
        {"sembol":"PHE","tarih":"2025-11-26","fiyat":1.379177},
        {"sembol":"PRY","tarih":"2025-11-26","fiyat":2.2455},
        {"sembol":"TLY","tarih":"2025-11-26","fiyat":2724.238934},
        {"sembol":"TP2","tarih":"2025-11-26","fiyat":1.535071},
        {"sembol":"PHE","tarih":"2025-11-27","fiyat":1.381856},
        {"sembol":"PRY","tarih":"2025-11-27","fiyat":2.24869},
        {"sembol":"TLY","tarih":"2025-11-27","fiyat":2721.188397},
        {"sembol":"TP2","tarih":"2025-11-27","fiyat":1.537281},
        {"sembol":"PHE","tarih":"2025-11-28","fiyat":1.38698},
        {"sembol":"PRY","tarih":"2025-11-28","fiyat":2.251757},
        {"sembol":"TLY","tarih":"2025-11-28","fiyat":2667.471199},
        {"sembol":"TP2","tarih":"2025-11-28","fiyat":1.539354},
        {"sembol":"PHE","tarih":"2025-12-01","fiyat":1.376069},
        {"sembol":"PRY","tarih":"2025-12-01","fiyat":2.260721},
        {"sembol":"TLY","tarih":"2025-12-01","fiyat":2674.595394},
        {"sembol":"TP2","tarih":"2025-12-01","fiyat":1.545958},
        {"sembol":"PHE","tarih":"2025-12-02","fiyat":1.397244},
        {"sembol":"PRY","tarih":"2025-12-02","fiyat":2.263819},
        {"sembol":"TLY","tarih":"2025-12-02","fiyat":2716.348887},
        {"sembol":"TP2","tarih":"2025-12-02","fiyat":1.548131},
        {"sembol":"PHE","tarih":"2025-12-03","fiyat":1.399202},
        {"sembol":"PRY","tarih":"2025-12-03","fiyat":2.266846},
        {"sembol":"TLY","tarih":"2025-12-03","fiyat":2716.935065},
        {"sembol":"TP2","tarih":"2025-12-03","fiyat":1.550258},
        {"sembol":"PHE","tarih":"2025-12-04","fiyat":1.396477},
        {"sembol":"PRY","tarih":"2025-12-04","fiyat":2.269731},
        {"sembol":"TLY","tarih":"2025-12-04","fiyat":2752.971496},
        {"sembol":"TP2","tarih":"2025-12-04","fiyat":1.552052},
        {"sembol":"PHE","tarih":"2025-12-05","fiyat":1.377409},
        {"sembol":"PRY","tarih":"2025-12-05","fiyat":2.27267},
        {"sembol":"TLY","tarih":"2025-12-05","fiyat":2759.514015},
        {"sembol":"TP2","tarih":"2025-12-05","fiyat":1.554256},
        {"sembol":"PHE","tarih":"2025-12-08","fiyat":1.406442},
        {"sembol":"PRY","tarih":"2025-12-08","fiyat":2.281725},
        {"sembol":"TLY","tarih":"2025-12-08","fiyat":2760.709445},
        {"sembol":"TP2","tarih":"2025-12-08","fiyat":1.560518},
        {"sembol":"PHE","tarih":"2025-12-09","fiyat":1.432988},
        {"sembol":"PRY","tarih":"2025-12-09","fiyat":2.28476},
        {"sembol":"TLY","tarih":"2025-12-09","fiyat":2777.378172},
        {"sembol":"TP2","tarih":"2025-12-09","fiyat":1.562598},
        {"sembol":"PHE","tarih":"2025-12-10","fiyat":1.44185},
        {"sembol":"PRY","tarih":"2025-12-10","fiyat":2.287783},
        {"sembol":"TLY","tarih":"2025-12-10","fiyat":2801.994486},
        {"sembol":"TP2","tarih":"2025-12-10","fiyat":1.564779},
        {"sembol":"PHE","tarih":"2025-12-11","fiyat":1.433017},
        {"sembol":"PRY","tarih":"2025-12-11","fiyat":2.290756},
        {"sembol":"TLY","tarih":"2025-12-11","fiyat":2773.644534},
        {"sembol":"TP2","tarih":"2025-12-11","fiyat":1.566863},
        {"sembol":"PHE","tarih":"2025-12-12","fiyat":1.446598},
        {"sembol":"PRY","tarih":"2025-12-12","fiyat":2.293907},
        {"sembol":"TLY","tarih":"2025-12-12","fiyat":2773.278951},
        {"sembol":"TP2","tarih":"2025-12-12","fiyat":1.569025},
        {"sembol":"PHE","tarih":"2025-12-15","fiyat":1.462894},
        {"sembol":"PRY","tarih":"2025-12-15","fiyat":2.302916},
        {"sembol":"TLY","tarih":"2025-12-15","fiyat":2811.673661},
        {"sembol":"TP2","tarih":"2025-12-15","fiyat":1.5753},
        {"sembol":"PHE","tarih":"2025-12-16","fiyat":1.475163},
        {"sembol":"PRY","tarih":"2025-12-16","fiyat":2.305922},
        {"sembol":"TLY","tarih":"2025-12-16","fiyat":2817.779829},
        {"sembol":"TP2","tarih":"2025-12-16","fiyat":1.577841},
        {"sembol":"PHE","tarih":"2025-12-17","fiyat":1.464597},
        {"sembol":"PRY","tarih":"2025-12-17","fiyat":2.308931},
        {"sembol":"TLY","tarih":"2025-12-17","fiyat":2839.84733},
        {"sembol":"TP2","tarih":"2025-12-17","fiyat":1.579933},
        {"sembol":"PHE","tarih":"2025-12-18","fiyat":1.461166},
        {"sembol":"PRY","tarih":"2025-12-18","fiyat":2.311797},
        {"sembol":"TLY","tarih":"2025-12-18","fiyat":2852.085092},
        {"sembol":"TP2","tarih":"2025-12-18","fiyat":1.581974},
        {"sembol":"PHE","tarih":"2025-12-19","fiyat":1.470761},
        {"sembol":"PRY","tarih":"2025-12-19","fiyat":2.314906},
        {"sembol":"TLY","tarih":"2025-12-19","fiyat":2842.124172},
        {"sembol":"TP2","tarih":"2025-12-19","fiyat":1.584046},
        {"sembol":"PHE","tarih":"2025-12-22","fiyat":1.475148},
        {"sembol":"PRY","tarih":"2025-12-22","fiyat":2.323934},
        {"sembol":"TLY","tarih":"2025-12-22","fiyat":2851.974412},
        {"sembol":"TP2","tarih":"2025-12-22","fiyat":1.590441},
        {"sembol":"PHE","tarih":"2025-12-23","fiyat":1.47063},
        {"sembol":"PRY","tarih":"2025-12-23","fiyat":2.327103},
        {"sembol":"TLY","tarih":"2025-12-23","fiyat":2844.442835},
        {"sembol":"TP2","tarih":"2025-12-23","fiyat":1.592686},
        {"sembol":"PHE","tarih":"2025-12-24","fiyat":1.461765},
        {"sembol":"PRY","tarih":"2025-12-24","fiyat":2.330094},
        {"sembol":"TLY","tarih":"2025-12-24","fiyat":2845.590983},
        {"sembol":"TP2","tarih":"2025-12-24","fiyat":1.594676},
        {"sembol":"PHE","tarih":"2025-12-25","fiyat":1.46582},
        {"sembol":"PRY","tarih":"2025-12-25","fiyat":2.333208},
        {"sembol":"TLY","tarih":"2025-12-25","fiyat":2865.033961},
        {"sembol":"TP2","tarih":"2025-12-25","fiyat":1.596834},
        {"sembol":"PHE","tarih":"2025-12-26","fiyat":1.463633},
        {"sembol":"PRY","tarih":"2025-12-26","fiyat":2.336214},
        {"sembol":"TLY","tarih":"2025-12-26","fiyat":2876.158717},
        {"sembol":"TP2","tarih":"2025-12-26","fiyat":1.598924},
        {"sembol":"PHE","tarih":"2025-12-29","fiyat":1.454851},
        {"sembol":"PRY","tarih":"2025-12-29","fiyat":2.345376},
        {"sembol":"TLY","tarih":"2025-12-29","fiyat":2852.616099},
        {"sembol":"TP2","tarih":"2025-12-29","fiyat":1.605328},
        {"sembol":"PHE","tarih":"2025-12-30","fiyat":1.440791},
        {"sembol":"PRY","tarih":"2025-12-30","fiyat":2.348388},
        {"sembol":"TLY","tarih":"2025-12-30","fiyat":2805.383101},
        {"sembol":"TP2","tarih":"2025-12-30","fiyat":1.607273},
        {"sembol":"PHE","tarih":"2025-12-31","fiyat":1.441649},
        {"sembol":"PRY","tarih":"2025-12-31","fiyat":2.351456},
        {"sembol":"TLY","tarih":"2025-12-31","fiyat":2930.287064},
        {"sembol":"TP2","tarih":"2025-12-31","fiyat":1.609639},
        {"sembol":"PHE","tarih":"2026-01-02","fiyat":1.446508},
        {"sembol":"PRY","tarih":"2026-01-02","fiyat":2.357554},
        {"sembol":"TLY","tarih":"2026-01-02","fiyat":2965.681554},
        {"sembol":"TP2","tarih":"2026-01-02","fiyat":1.613895},
        {"sembol":"PHE","tarih":"2026-01-05","fiyat":1.47852},
        {"sembol":"PRY","tarih":"2026-01-05","fiyat":2.366882},
        {"sembol":"TLY","tarih":"2026-01-05","fiyat":2988.817499},
        {"sembol":"TP2","tarih":"2026-01-05","fiyat":1.620432},
        {"sembol":"PHE","tarih":"2026-01-06","fiyat":1.506734},
        {"sembol":"PRY","tarih":"2026-01-06","fiyat":2.369991},
        {"sembol":"TLY","tarih":"2026-01-06","fiyat":3017.86315},
        {"sembol":"TP2","tarih":"2026-01-06","fiyat":1.62243},
        {"sembol":"PHE","tarih":"2026-01-07","fiyat":1.548783},
        {"sembol":"PRY","tarih":"2026-01-07","fiyat":2.373182},
        {"sembol":"TLY","tarih":"2026-01-07","fiyat":3038.116769},
        {"sembol":"TP2","tarih":"2026-01-07","fiyat":1.624648},
        {"sembol":"PHE","tarih":"2026-01-08","fiyat":1.548363},
        {"sembol":"PRY","tarih":"2026-01-08","fiyat":2.376224},
        {"sembol":"TLY","tarih":"2026-01-08","fiyat":3064.113045},
        {"sembol":"TP2","tarih":"2026-01-08","fiyat":1.626685},
        {"sembol":"PHE","tarih":"2026-01-09","fiyat":1.560691},
        {"sembol":"PRY","tarih":"2026-01-09","fiyat":2.379254},
        {"sembol":"TLY","tarih":"2026-01-09","fiyat":3073.05351},
        {"sembol":"TP2","tarih":"2026-01-09","fiyat":1.62886},
        {"sembol":"PHE","tarih":"2026-01-12","fiyat":1.561153},
        {"sembol":"PRY","tarih":"2026-01-12","fiyat":2.388452},
        {"sembol":"TLY","tarih":"2026-01-12","fiyat":3107.839228},
        {"sembol":"TP2","tarih":"2026-01-12","fiyat":1.635163},
        {"sembol":"PHE","tarih":"2026-01-13","fiyat":1.57177},
        {"sembol":"PRY","tarih":"2026-01-13","fiyat":2.391534},
        {"sembol":"TLY","tarih":"2026-01-13","fiyat":3120.380466},
        {"sembol":"TP2","tarih":"2026-01-13","fiyat":1.637326},
        {"sembol":"PHE","tarih":"2026-01-14","fiyat":1.582967},
        {"sembol":"PRY","tarih":"2026-01-14","fiyat":2.394638},
        {"sembol":"TLY","tarih":"2026-01-14","fiyat":3124.833334},
        {"sembol":"TP2","tarih":"2026-01-14","fiyat":1.639423},
        {"sembol":"PHE","tarih":"2026-01-15","fiyat":1.583653},
        {"sembol":"PRY","tarih":"2026-01-15","fiyat":2.397673},
        {"sembol":"TLY","tarih":"2026-01-15","fiyat":3124.869087},
        {"sembol":"TP2","tarih":"2026-01-15","fiyat":1.641483},
        {"sembol":"PHE","tarih":"2026-01-16","fiyat":1.595676},
        {"sembol":"PRY","tarih":"2026-01-16","fiyat":2.400752},
        {"sembol":"TLY","tarih":"2026-01-16","fiyat":3158.094673},
        {"sembol":"TP2","tarih":"2026-01-16","fiyat":1.643628},
        {"sembol":"PHE","tarih":"2026-01-19","fiyat":1.624664},
        {"sembol":"PRY","tarih":"2026-01-19","fiyat":2.410231},
        {"sembol":"TLY","tarih":"2026-01-19","fiyat":3199.220448},
        {"sembol":"TP2","tarih":"2026-01-19","fiyat":1.650142},
        {"sembol":"PHE","tarih":"2026-01-20","fiyat":1.633544},
        {"sembol":"PRY","tarih":"2026-01-20","fiyat":2.413451},
        {"sembol":"TLY","tarih":"2026-01-20","fiyat":3220.543663},
        {"sembol":"TP2","tarih":"2026-01-20","fiyat":1.652313},
        {"sembol":"PHE","tarih":"2026-01-21","fiyat":1.624118},
        {"sembol":"PRY","tarih":"2026-01-21","fiyat":2.416587},
        {"sembol":"TLY","tarih":"2026-01-21","fiyat":3232.995435},
        {"sembol":"TP2","tarih":"2026-01-21","fiyat":1.654463},
        {"sembol":"PHE","tarih":"2026-01-22","fiyat":1.637386},
        {"sembol":"PRY","tarih":"2026-01-22","fiyat":2.419745},
        {"sembol":"TLY","tarih":"2026-01-22","fiyat":3266.193226},
        {"sembol":"TP2","tarih":"2026-01-22","fiyat":1.656656},
        {"sembol":"PHE","tarih":"2026-01-23","fiyat":1.704261},
        {"sembol":"PRY","tarih":"2026-01-23","fiyat":2.423116},
        {"sembol":"TLY","tarih":"2026-01-23","fiyat":3251.927966},
        {"sembol":"TP2","tarih":"2026-01-23","fiyat":1.658838},
        {"sembol":"PHE","tarih":"2026-01-26","fiyat":1.726028},
        {"sembol":"PRY","tarih":"2026-01-26","fiyat":2.4328},
        {"sembol":"TLY","tarih":"2026-01-26","fiyat":3242.260249},
        {"sembol":"TP2","tarih":"2026-01-26","fiyat":1.66548},
        {"sembol":"PHE","tarih":"2026-01-27","fiyat":1.745297},
        {"sembol":"PRY","tarih":"2026-01-27","fiyat":2.43659},
        {"sembol":"TLY","tarih":"2026-01-27","fiyat":3272.629818},
        {"sembol":"TP2","tarih":"2026-01-27","fiyat":1.668325},
        {"sembol":"PHE","tarih":"2026-01-28","fiyat":1.764306},
        {"sembol":"PRY","tarih":"2026-01-28","fiyat":2.440103},
        {"sembol":"TLY","tarih":"2026-01-28","fiyat":3287.619631},
        {"sembol":"TP2","tarih":"2026-01-28","fiyat":1.670943},
        {"sembol":"PHE","tarih":"2026-01-29","fiyat":1.782468},
        {"sembol":"PRY","tarih":"2026-01-29","fiyat":2.443399},
        {"sembol":"TLY","tarih":"2026-01-29","fiyat":3353.821296},
        {"sembol":"TP2","tarih":"2026-01-29","fiyat":1.673339},
        {"sembol":"PHE","tarih":"2026-01-30","fiyat":1.862308},
        {"sembol":"PRY","tarih":"2026-01-30","fiyat":2.446556},
        {"sembol":"TLY","tarih":"2026-01-30","fiyat":3393.579372},
        {"sembol":"TP2","tarih":"2026-01-30","fiyat":1.675544},
        {"sembol":"PHE","tarih":"2026-02-02","fiyat":1.870723},
        {"sembol":"PRY","tarih":"2026-02-02","fiyat":2.455378},
        {"sembol":"TLY","tarih":"2026-02-02","fiyat":3385.757573},
        {"sembol":"TP2","tarih":"2026-02-02","fiyat":1.681765},
        {"sembol":"PHE","tarih":"2026-02-03","fiyat":1.86655},
        {"sembol":"PRY","tarih":"2026-02-03","fiyat":2.458039},
        {"sembol":"TLY","tarih":"2026-02-03","fiyat":3395.303583},
        {"sembol":"TP2","tarih":"2026-02-03","fiyat":1.683595},
        {"sembol":"PHE","tarih":"2026-02-04","fiyat":1.895986},
        {"sembol":"PRY","tarih":"2026-02-04","fiyat":2.461277},
        {"sembol":"TLY","tarih":"2026-02-04","fiyat":3404.067693},
        {"sembol":"TP2","tarih":"2026-02-04","fiyat":1.68602},
        {"sembol":"PHE","tarih":"2026-02-05","fiyat":1.904818},
        {"sembol":"PRY","tarih":"2026-02-05","fiyat":2.464314},
        {"sembol":"TLY","tarih":"2026-02-05","fiyat":3426.457106},
        {"sembol":"TP2","tarih":"2026-02-05","fiyat":1.688046},
        {"sembol":"PHE","tarih":"2026-02-06","fiyat":1.922399},
        {"sembol":"PRY","tarih":"2026-02-06","fiyat":2.467412},
        {"sembol":"TLY","tarih":"2026-02-06","fiyat":3407.720471},
        {"sembol":"TP2","tarih":"2026-02-06","fiyat":1.690161},
        {"sembol":"PHE","tarih":"2026-02-09","fiyat":1.931635},
        {"sembol":"PRY","tarih":"2026-02-09","fiyat":2.476529},
        {"sembol":"TLY","tarih":"2026-02-09","fiyat":3415.896103},
        {"sembol":"TP2","tarih":"2026-02-09","fiyat":1.696589},
        {"sembol":"PHE","tarih":"2026-02-10","fiyat":1.970458},
        {"sembol":"PRY","tarih":"2026-02-10","fiyat":2.479634},
        {"sembol":"TLY","tarih":"2026-02-10","fiyat":3454.746186},
        {"sembol":"TP2","tarih":"2026-02-10","fiyat":1.698543},
        {"sembol":"PHE","tarih":"2026-02-11","fiyat":2.002924},
        {"sembol":"PRY","tarih":"2026-02-11","fiyat":2.482524},
        {"sembol":"TLY","tarih":"2026-02-11","fiyat":3466.229933},
        {"sembol":"TP2","tarih":"2026-02-11","fiyat":1.700712},
        {"sembol":"PHE","tarih":"2026-02-12","fiyat":2.034847},
        {"sembol":"PRY","tarih":"2026-02-12","fiyat":2.485425},
        {"sembol":"TLY","tarih":"2026-02-12","fiyat":3485.659398},
        {"sembol":"TP2","tarih":"2026-02-12","fiyat":1.70267},
        {"sembol":"PHE","tarih":"2026-02-13","fiyat":2.061393},
        {"sembol":"PRY","tarih":"2026-02-13","fiyat":2.488662},
        {"sembol":"TLY","tarih":"2026-02-13","fiyat":3553.47545},
        {"sembol":"TP2","tarih":"2026-02-13","fiyat":1.704931},
        {"sembol":"PHE","tarih":"2026-02-16","fiyat":2.090189},
        {"sembol":"PRY","tarih":"2026-02-16","fiyat":2.49786},
        {"sembol":"TLY","tarih":"2026-02-16","fiyat":3571.210026},
        {"sembol":"TP2","tarih":"2026-02-16","fiyat":1.711345},
        {"sembol":"PHE","tarih":"2026-02-17","fiyat":2.103045},
        {"sembol":"PRY","tarih":"2026-02-17","fiyat":2.501093},
        {"sembol":"TLY","tarih":"2026-02-17","fiyat":3606.279823},
        {"sembol":"TP2","tarih":"2026-02-17","fiyat":1.713539},
        {"sembol":"PHE","tarih":"2026-02-18","fiyat":2.1259},
        {"sembol":"PRY","tarih":"2026-02-18","fiyat":2.504511},
        {"sembol":"TLY","tarih":"2026-02-18","fiyat":3626.341408},
        {"sembol":"TP2","tarih":"2026-02-18","fiyat":1.715898},
        {"sembol":"PHE","tarih":"2026-02-19","fiyat":2.12509},
        {"sembol":"PRY","tarih":"2026-02-19","fiyat":2.507683},
        {"sembol":"TLY","tarih":"2026-02-19","fiyat":3667.611871},
        {"sembol":"TP2","tarih":"2026-02-19","fiyat":1.718105},
        {"sembol":"PHE","tarih":"2026-02-20","fiyat":2.112341},
        {"sembol":"PRY","tarih":"2026-02-20","fiyat":2.510336},
        {"sembol":"TLY","tarih":"2026-02-20","fiyat":3616.118086},
        {"sembol":"TP2","tarih":"2026-02-20","fiyat":1.719975},
        {"sembol":"PHE","tarih":"2026-02-23","fiyat":2.181667},
        {"sembol":"PRY","tarih":"2026-02-23","fiyat":2.519371},
        {"sembol":"TLY","tarih":"2026-02-23","fiyat":3648.369268},
        {"sembol":"TP2","tarih":"2026-02-23","fiyat":1.726114},
        {"sembol":"PHE","tarih":"2026-02-24","fiyat":2.221405},
        {"sembol":"PRY","tarih":"2026-02-24","fiyat":2.522634},
        {"sembol":"TLY","tarih":"2026-02-24","fiyat":3816.506496},
        {"sembol":"TP2","tarih":"2026-02-24","fiyat":1.728408},
        {"sembol":"PHE","tarih":"2026-02-25","fiyat":2.226113},
        {"sembol":"PRY","tarih":"2026-02-25","fiyat":2.525875},
        {"sembol":"TLY","tarih":"2026-02-25","fiyat":3886.618443},
        {"sembol":"TP2","tarih":"2026-02-25","fiyat":1.730626},
        {"sembol":"PHE","tarih":"2026-02-26","fiyat":2.25081},
        {"sembol":"PRY","tarih":"2026-02-26","fiyat":2.52909},
        {"sembol":"TLY","tarih":"2026-02-26","fiyat":3821.607079},
        {"sembol":"TP2","tarih":"2026-02-26","fiyat":1.732768},
        {"sembol":"PHE","tarih":"2026-02-27","fiyat":2.271802},
        {"sembol":"PRY","tarih":"2026-02-27","fiyat":2.53228},
        {"sembol":"TLY","tarih":"2026-02-27","fiyat":3899.452408},
        {"sembol":"TP2","tarih":"2026-02-27","fiyat":1.734893},
        {"sembol":"PHE","tarih":"2026-03-02","fiyat":2.272566},
        {"sembol":"PRY","tarih":"2026-03-02","fiyat":2.541917},
        {"sembol":"TLY","tarih":"2026-03-02","fiyat":3934.234318},
        {"sembol":"TP2","tarih":"2026-03-02","fiyat":1.741497},
        {"sembol":"PHE","tarih":"2026-03-03","fiyat":2.247888},
        {"sembol":"PRY","tarih":"2026-03-03","fiyat":2.544448},
        {"sembol":"TLY","tarih":"2026-03-03","fiyat":3904.525114},
        {"sembol":"TP2","tarih":"2026-03-03","fiyat":1.743539},
        {"sembol":"PHE","tarih":"2026-03-04","fiyat":2.274028},
        {"sembol":"PRY","tarih":"2026-03-04","fiyat":2.547517},
        {"sembol":"TLY","tarih":"2026-03-04","fiyat":3926.182939},
        {"sembol":"TP2","tarih":"2026-03-04","fiyat":1.745496},
        {"sembol":"PHE","tarih":"2026-03-05","fiyat":2.302507},
        {"sembol":"PRY","tarih":"2026-03-05","fiyat":2.549653},
        {"sembol":"TLY","tarih":"2026-03-05","fiyat":3992.687834},
        {"sembol":"TP2","tarih":"2026-03-05","fiyat":1.74723},
        {"sembol":"PHE","tarih":"2026-03-06","fiyat":2.34874},
        {"sembol":"PRY","tarih":"2026-03-06","fiyat":2.552958},
        {"sembol":"TLY","tarih":"2026-03-06","fiyat":4139.27297},
        {"sembol":"TP2","tarih":"2026-03-06","fiyat":1.749075},
        {"sembol":"PHE","tarih":"2026-03-09","fiyat":2.330562},
        {"sembol":"PRY","tarih":"2026-03-09","fiyat":2.562793},
        {"sembol":"TLY","tarih":"2026-03-09","fiyat":4157.909345},
        {"sembol":"TP2","tarih":"2026-03-09","fiyat":1.755752},
        {"sembol":"PHE","tarih":"2026-03-10","fiyat":2.351917},
        {"sembol":"PRY","tarih":"2026-03-10","fiyat":2.564088},
        {"sembol":"TLY","tarih":"2026-03-10","fiyat":4141.572008},
        {"sembol":"TP2","tarih":"2026-03-10","fiyat":1.756878},
        {"sembol":"PHE","tarih":"2026-03-11","fiyat":2.398264},
        {"sembol":"PRY","tarih":"2026-03-11","fiyat":2.568076},
        {"sembol":"TLY","tarih":"2026-03-11","fiyat":4269.92972},
        {"sembol":"TP2","tarih":"2026-03-11","fiyat":1.759662},
        {"sembol":"PHE","tarih":"2026-03-12","fiyat":2.397065},
        {"sembol":"PRY","tarih":"2026-03-12","fiyat":2.571041},
        {"sembol":"TLY","tarih":"2026-03-12","fiyat":4308.710024},
        {"sembol":"TP2","tarih":"2026-03-12","fiyat":1.761846},
        {"sembol":"PHE","tarih":"2026-03-13","fiyat":2.413382},
        {"sembol":"PRY","tarih":"2026-03-13","fiyat":2.573755},
        {"sembol":"TLY","tarih":"2026-03-13","fiyat":4321.293141},
        {"sembol":"TP2","tarih":"2026-03-13","fiyat":1.763986},
        {"sembol":"PHE","tarih":"2026-03-16","fiyat":2.393792},
        {"sembol":"PRY","tarih":"2026-03-16","fiyat":2.583297},
        {"sembol":"TLY","tarih":"2026-03-16","fiyat":4296.755184},
        {"sembol":"TP2","tarih":"2026-03-16","fiyat":1.769968},
        {"sembol":"PHE","tarih":"2026-03-17","fiyat":2.398859},
        {"sembol":"PRY","tarih":"2026-03-17","fiyat":2.586469},
        {"sembol":"TLY","tarih":"2026-03-17","fiyat":4288.244306},
        {"sembol":"TP2","tarih":"2026-03-17","fiyat":1.77213},
        {"sembol":"PHE","tarih":"2026-03-18","fiyat":2.426963},
        {"sembol":"PRY","tarih":"2026-03-18","fiyat":2.589958},
        {"sembol":"TLY","tarih":"2026-03-18","fiyat":4372.563125},
        {"sembol":"TP2","tarih":"2026-03-18","fiyat":1.774494},
        {"sembol":"PHE","tarih":"2026-03-19","fiyat":2.431588},
        {"sembol":"PRY","tarih":"2026-03-19","fiyat":2.594431},
        {"sembol":"TLY","tarih":"2026-03-19","fiyat":4430.303237},
        {"sembol":"TP2","tarih":"2026-03-19","fiyat":1.778038},
        {"sembol":"PHE","tarih":"2026-03-23","fiyat":2.40375},
        {"sembol":"PRY","tarih":"2026-03-23","fiyat":2.607994},
        {"sembol":"TLY","tarih":"2026-03-23","fiyat":4443.164878},
        {"sembol":"TP2","tarih":"2026-03-23","fiyat":1.787262},
        {"sembol":"PHE","tarih":"2026-03-24","fiyat":2.461937},
        {"sembol":"PRY","tarih":"2026-03-24","fiyat":2.610862},
        {"sembol":"TLY","tarih":"2026-03-24","fiyat":4490.202602},
        {"sembol":"TP2","tarih":"2026-03-24","fiyat":1.789307},
        {"sembol":"PHE","tarih":"2026-03-25","fiyat":2.498236},
        {"sembol":"PRY","tarih":"2026-03-25","fiyat":2.614361},
        {"sembol":"TLY","tarih":"2026-03-25","fiyat":4533.997619},
        {"sembol":"TP2","tarih":"2026-03-25","fiyat":1.791535},
        {"sembol":"PHE","tarih":"2026-03-26","fiyat":2.546488},
        {"sembol":"PRY","tarih":"2026-03-26","fiyat":2.617881},
        {"sembol":"TLY","tarih":"2026-03-26","fiyat":4581.357473},
        {"sembol":"TP2","tarih":"2026-03-26","fiyat":1.793869},
        {"sembol":"PHE","tarih":"2026-03-27","fiyat":2.562147},
        {"sembol":"PRY","tarih":"2026-03-27","fiyat":2.621012},
        {"sembol":"TLY","tarih":"2026-03-27","fiyat":4605.144851},
        {"sembol":"TP2","tarih":"2026-03-27","fiyat":1.795948},
        {"sembol":"PHE","tarih":"2026-03-30","fiyat":2.572269},
        {"sembol":"PRY","tarih":"2026-03-30","fiyat":2.630968},
        {"sembol":"TLY","tarih":"2026-03-30","fiyat":4630.814629},
        {"sembol":"TP2","tarih":"2026-03-30","fiyat":1.80295},
        {"sembol":"PHE","tarih":"2026-03-31","fiyat":2.580167},
        {"sembol":"PRY","tarih":"2026-03-31","fiyat":2.633699},
        {"sembol":"TLY","tarih":"2026-03-31","fiyat":4638.074312},
        {"sembol":"TP2","tarih":"2026-03-31","fiyat":1.804633},
        {"sembol":"PHE","tarih":"2026-04-01","fiyat":2.606992},
        {"sembol":"PRY","tarih":"2026-04-01","fiyat":2.637275},
        {"sembol":"TLY","tarih":"2026-04-01","fiyat":4686.836903},
        {"sembol":"TP2","tarih":"2026-04-01","fiyat":1.806812},
        {"sembol":"PHE","tarih":"2026-04-02","fiyat":2.622766},
        {"sembol":"PRY","tarih":"2026-04-02","fiyat":2.641179},
        {"sembol":"TLY","tarih":"2026-04-02","fiyat":4718.012403},
        {"sembol":"TP2","tarih":"2026-04-02","fiyat":1.809584},
        {"sembol":"PHE","tarih":"2026-04-03","fiyat":2.638986},
        {"sembol":"PRY","tarih":"2026-04-03","fiyat":2.644617},
        {"sembol":"TLY","tarih":"2026-04-03","fiyat":4737.764674},
        {"sembol":"TP2","tarih":"2026-04-03","fiyat":1.811925},
        {"sembol":"PHE","tarih":"2026-04-06","fiyat":2.631541},
        {"sembol":"PRY","tarih":"2026-04-06","fiyat":2.65499},
        {"sembol":"TLY","tarih":"2026-04-06","fiyat":4750.269563},
        {"sembol":"TP2","tarih":"2026-04-06","fiyat":1.818912},
        {"sembol":"PHE","tarih":"2026-04-07","fiyat":2.648981},
        {"sembol":"PRY","tarih":"2026-04-07","fiyat":2.658404},
        {"sembol":"TLY","tarih":"2026-04-07","fiyat":4817.795883},
        {"sembol":"TP2","tarih":"2026-04-07","fiyat":1.821398},
        {"sembol":"PHE","tarih":"2026-04-08","fiyat":2.638286},
        {"sembol":"PRY","tarih":"2026-04-08","fiyat":2.661722},
        {"sembol":"TLY","tarih":"2026-04-08","fiyat":4817.261106},
        {"sembol":"TP2","tarih":"2026-04-08","fiyat":1.823738},
        {"sembol":"PHE","tarih":"2026-04-09","fiyat":2.725876},
        {"sembol":"PRY","tarih":"2026-04-09","fiyat":2.666445},
        {"sembol":"TLY","tarih":"2026-04-09","fiyat":4891.196475},
        {"sembol":"TP2","tarih":"2026-04-09","fiyat":1.827211},
        {"sembol":"PHE","tarih":"2026-04-10","fiyat":2.722281},
        {"sembol":"PRY","tarih":"2026-04-10","fiyat":2.670574},
        {"sembol":"TLY","tarih":"2026-04-10","fiyat":4929.565236},
        {"sembol":"TP2","tarih":"2026-04-10","fiyat":1.829682},
        {"sembol":"PHE","tarih":"2026-04-13","fiyat":2.768049},
        {"sembol":"PRY","tarih":"2026-04-13","fiyat":2.681204},
        {"sembol":"TLY","tarih":"2026-04-13","fiyat":4986.560092},
        {"sembol":"TP2","tarih":"2026-04-13","fiyat":1.836915},
        {"sembol":"PHE","tarih":"2026-04-14","fiyat":2.770983},
        {"sembol":"PRY","tarih":"2026-04-14","fiyat":2.684218},
        {"sembol":"TLY","tarih":"2026-04-14","fiyat":4965.152719},
        {"sembol":"TP2","tarih":"2026-04-14","fiyat":1.839223},
        {"sembol":"PHE","tarih":"2026-04-15","fiyat":2.765117},
        {"sembol":"PRY","tarih":"2026-04-15","fiyat":2.688726},
        {"sembol":"TLY","tarih":"2026-04-15","fiyat":5016.999844},
        {"sembol":"TP2","tarih":"2026-04-15","fiyat":1.842151},
        {"sembol":"PHE","tarih":"2026-04-16","fiyat":2.773872},
        {"sembol":"PRY","tarih":"2026-04-16","fiyat":2.693099},
        {"sembol":"TLY","tarih":"2026-04-16","fiyat":5030.556871},
        {"sembol":"TP2","tarih":"2026-04-16","fiyat":1.84518},
        {"sembol":"PHE","tarih":"2026-04-17","fiyat":2.767785},
        {"sembol":"PRY","tarih":"2026-04-17","fiyat":2.696862},
        {"sembol":"TLY","tarih":"2026-04-17","fiyat":5057.675737},
        {"sembol":"TP2","tarih":"2026-04-17","fiyat":1.847653},
        {"sembol":"PHE","tarih":"2026-04-20","fiyat":2.822538},
        {"sembol":"PRY","tarih":"2026-04-20","fiyat":2.706947},
        {"sembol":"TLY","tarih":"2026-04-20","fiyat":5142.418363},
        {"sembol":"TP2","tarih":"2026-04-20","fiyat":1.854466},
        {"sembol":"PHE","tarih":"2026-04-21","fiyat":2.828791},
        {"sembol":"PRY","tarih":"2026-04-21","fiyat":2.710433},
        {"sembol":"TLY","tarih":"2026-04-21","fiyat":5087.722908},
        {"sembol":"TP2","tarih":"2026-04-21","fiyat":1.856793},
        {"sembol":"PHE","tarih":"2026-04-22","fiyat":2.830321},
        {"sembol":"PRY","tarih":"2026-04-22","fiyat":2.713819},
        {"sembol":"TLY","tarih":"2026-04-22","fiyat":5099.616212},
        {"sembol":"TP2","tarih":"2026-04-22","fiyat":1.859155},
        {"sembol":"PHE","tarih":"2026-04-24","fiyat":2.82182},
        {"sembol":"PRY","tarih":"2026-04-24","fiyat":2.720292},
        {"sembol":"TLY","tarih":"2026-04-24","fiyat":5097.623979},
        {"sembol":"TP2","tarih":"2026-04-24","fiyat":1.863613},
        {"sembol":"PHE","tarih":"2026-04-27","fiyat":2.828884},
        {"sembol":"PRY","tarih":"2026-04-27","fiyat":2.730206},
        {"sembol":"TLY","tarih":"2026-04-27","fiyat":5118.660651},
        {"sembol":"TP2","tarih":"2026-04-27","fiyat":1.870506},
        {"sembol":"PHE","tarih":"2026-04-28","fiyat":2.856028},
        {"sembol":"PRY","tarih":"2026-04-28","fiyat":2.733715},
        {"sembol":"TLY","tarih":"2026-04-28","fiyat":5216.385597},
        {"sembol":"TP2","tarih":"2026-04-28","fiyat":1.872743},
        {"sembol":"PHE","tarih":"2026-04-29","fiyat":2.817793},
        {"sembol":"PRY","tarih":"2026-04-29","fiyat":2.736998},
        {"sembol":"TLY","tarih":"2026-04-29","fiyat":5213.487578},
        {"sembol":"TP2","tarih":"2026-04-29","fiyat":1.87505},
        {"sembol":"PHE","tarih":"2026-04-30","fiyat":2.816142},
        {"sembol":"PRY","tarih":"2026-04-30","fiyat":2.740376},
        {"sembol":"TLY","tarih":"2026-04-30","fiyat":5223.812438},
        {"sembol":"TP2","tarih":"2026-04-30","fiyat":1.877419},
        {"sembol":"PHE","tarih":"2026-05-04","fiyat":2.858748},
        {"sembol":"PRY","tarih":"2026-05-04","fiyat":2.753907},
        {"sembol":"TLY","tarih":"2026-05-04","fiyat":5265.226726},
        {"sembol":"TP2","tarih":"2026-05-04","fiyat":1.886536},
        {"sembol":"PHE","tarih":"2026-05-05","fiyat":2.855704},
        {"sembol":"PRY","tarih":"2026-05-05","fiyat":2.757151},
        {"sembol":"TLY","tarih":"2026-05-05","fiyat":5270.988891},
        {"sembol":"TP2","tarih":"2026-05-05","fiyat":1.888844},
        {"sembol":"PHE","tarih":"2026-05-06","fiyat":2.871541},
        {"sembol":"PRY","tarih":"2026-05-06","fiyat":2.760498},
        {"sembol":"TLY","tarih":"2026-05-06","fiyat":5319.937078},
        {"sembol":"TP2","tarih":"2026-05-06","fiyat":1.89125},
        {"sembol":"PHE","tarih":"2026-05-07","fiyat":2.893337},
        {"sembol":"PRY","tarih":"2026-05-07","fiyat":2.764651},
        {"sembol":"TLY","tarih":"2026-05-07","fiyat":5381.651019},
        {"sembol":"TP2","tarih":"2026-05-07","fiyat":1.89437},
        {"sembol":"PHE","tarih":"2026-05-08","fiyat":2.919987},
        {"sembol":"PRY","tarih":"2026-05-08","fiyat":2.769201},
        {"sembol":"TLY","tarih":"2026-05-08","fiyat":5431.088422},
        {"sembol":"TP2","tarih":"2026-05-08","fiyat":1.897681},
        {"sembol":"PHE","tarih":"2026-05-11","fiyat":2.912932},
        {"sembol":"PRY","tarih":"2026-05-11","fiyat":2.779245},
        {"sembol":"TLY","tarih":"2026-05-11","fiyat":5429.254939},
        {"sembol":"TP2","tarih":"2026-05-11","fiyat":1.904709},
        {"sembol":"PHE","tarih":"2026-05-12","fiyat":2.92482},
        {"sembol":"PRY","tarih":"2026-05-12","fiyat":2.782349},
        {"sembol":"TLY","tarih":"2026-05-12","fiyat":5487.503657},
        {"sembol":"TP2","tarih":"2026-05-12","fiyat":1.907},
        {"sembol":"PHE","tarih":"2026-05-13","fiyat":2.932508},
        {"sembol":"PRY","tarih":"2026-05-13","fiyat":2.785663},
        {"sembol":"TLY","tarih":"2026-05-13","fiyat":5508.739481},
        {"sembol":"TP2","tarih":"2026-05-13","fiyat":1.90897},
        {"sembol":"PHE","tarih":"2026-05-14","fiyat":2.940961},
        {"sembol":"PRY","tarih":"2026-05-14","fiyat":2.789579},
        {"sembol":"TLY","tarih":"2026-05-14","fiyat":5489.550424},
        {"sembol":"TP2","tarih":"2026-05-14","fiyat":1.91169},
        {"sembol":"PHE","tarih":"2026-05-15","fiyat":2.947942},
        {"sembol":"PRY","tarih":"2026-05-15","fiyat":2.793582},
        {"sembol":"TLY","tarih":"2026-05-15","fiyat":5407.951202},
        {"sembol":"TP2","tarih":"2026-05-15","fiyat":1.914269},
        {"sembol":"PHE","tarih":"2026-05-18","fiyat":2.88907},
        {"sembol":"PRY","tarih":"2026-05-18","fiyat":2.804436},
        {"sembol":"TLY","tarih":"2026-05-18","fiyat":5488.8942},
        {"sembol":"TP2","tarih":"2026-05-18","fiyat":1.921661},
        {"sembol":"PHE","tarih":"2026-05-20","fiyat":2.891955},
        {"sembol":"PRY","tarih":"2026-05-20","fiyat":2.811198},
        {"sembol":"TLY","tarih":"2026-05-20","fiyat":5516.308655},
        {"sembol":"TP2","tarih":"2026-05-20","fiyat":1.926364},
        {"sembol":"PHE","tarih":"2026-05-21","fiyat":2.905221},
        {"sembol":"PRY","tarih":"2026-05-21","fiyat":2.814588},
        {"sembol":"TLY","tarih":"2026-05-21","fiyat":5518.513245},
        {"sembol":"TP2","tarih":"2026-05-21","fiyat":1.928635},
        {"sembol":"PHE","tarih":"2026-05-22","fiyat":2.778949},
        {"sembol":"PRY","tarih":"2026-05-22","fiyat":2.818197},
        {"sembol":"TLY","tarih":"2026-05-22","fiyat":5285.613},
        {"sembol":"TP2","tarih":"2026-05-22","fiyat":1.931111},
        {"sembol":"PHE","tarih":"2026-05-25","fiyat":2.827022},
        {"sembol":"PRY","tarih":"2026-05-25","fiyat":2.828177},
        {"sembol":"TLY","tarih":"2026-05-25","fiyat":5479.810701},
        {"sembol":"TP2","tarih":"2026-05-25","fiyat":1.938056},
        {"sembol":"PHE","tarih":"2026-05-26","fiyat":2.84544},
        {"sembol":"PRY","tarih":"2026-05-26","fiyat":2.831813},
        {"sembol":"TLY","tarih":"2026-05-26","fiyat":5552.06271},
        {"sembol":"TP2","tarih":"2026-05-26","fiyat":1.940285},
        {"sembol":"PHE","tarih":"2026-06-01","fiyat":2.86433},
        {"sembol":"PRY","tarih":"2026-06-01","fiyat":2.854022},
        {"sembol":"TLY","tarih":"2026-06-01","fiyat":5670.943028},
        {"sembol":"TP2","tarih":"2026-06-01","fiyat":1.955275},
        {"sembol":"PHE","tarih":"2026-06-02","fiyat":2.899997},
        {"sembol":"PRY","tarih":"2026-06-02","fiyat":2.857961},
        {"sembol":"TLY","tarih":"2026-06-02","fiyat":5616.323305},
        {"sembol":"TP2","tarih":"2026-06-02","fiyat":1.958375},
        {"sembol":"PHE","tarih":"2026-06-03","fiyat":3.008753},
        {"sembol":"PRY","tarih":"2026-06-03","fiyat":2.861448},
        {"sembol":"TLY","tarih":"2026-06-03","fiyat":5694.968942},
        {"sembol":"TP2","tarih":"2026-06-03","fiyat":1.961022},
        {"sembol":"PHE","tarih":"2026-06-04","fiyat":3.048807},
        {"sembol":"PRY","tarih":"2026-06-04","fiyat":2.865226},
        {"sembol":"TLY","tarih":"2026-06-04","fiyat":5781.730326},
        {"sembol":"TP2","tarih":"2026-06-04","fiyat":1.96339},
        {"sembol":"PHE","tarih":"2026-06-05","fiyat":3.10418},
        {"sembol":"PRY","tarih":"2026-06-05","fiyat":2.868954},
        {"sembol":"TLY","tarih":"2026-06-05","fiyat":5811.277955},
        {"sembol":"TP2","tarih":"2026-06-05","fiyat":1.965988},
        {"sembol":"PHE","tarih":"2026-06-08","fiyat":3.143424},
        {"sembol":"PRY","tarih":"2026-06-08","fiyat":2.880051},
        {"sembol":"TLY","tarih":"2026-06-08","fiyat":5821.33936},
        {"sembol":"TP2","tarih":"2026-06-08","fiyat":1.973559},
        {"sembol":"PHE","tarih":"2026-06-09","fiyat":3.236871},
        {"sembol":"PRY","tarih":"2026-06-09","fiyat":2.883597},
        {"sembol":"TLY","tarih":"2026-06-09","fiyat":5908.973645},
        {"sembol":"TP2","tarih":"2026-06-09","fiyat":1.976129},
        {"sembol":"PHE","tarih":"2026-06-10","fiyat":3.269763},
        {"sembol":"PRY","tarih":"2026-06-10","fiyat":2.887302},
        {"sembol":"TLY","tarih":"2026-06-10","fiyat":6009.373064},
        {"sembol":"TP2","tarih":"2026-06-10","fiyat":1.978683},
        {"sembol":"PHE","tarih":"2026-06-11","fiyat":3.292996},
        {"sembol":"PRY","tarih":"2026-06-11","fiyat":2.891147},
        {"sembol":"TLY","tarih":"2026-06-11","fiyat":6063.543833},
        {"sembol":"TP2","tarih":"2026-06-11","fiyat":1.981275},
        {"sembol":"PHE","tarih":"2026-06-12","fiyat":3.329608},
        {"sembol":"PRY","tarih":"2026-06-12","fiyat":2.894925},
        {"sembol":"TLY","tarih":"2026-06-12","fiyat":6186.818441},
        {"sembol":"TP2","tarih":"2026-06-12","fiyat":1.983827},
        {"sembol":"PHE","tarih":"2026-06-15","fiyat":3.405477},
        {"sembol":"PRY","tarih":"2026-06-15","fiyat":2.906405},
        {"sembol":"TLY","tarih":"2026-06-15","fiyat":6248.883328},
        {"sembol":"TP2","tarih":"2026-06-15","fiyat":1.991681},
        {"sembol":"PHE","tarih":"2026-06-16","fiyat":3.49162},
        {"sembol":"PRY","tarih":"2026-06-16","fiyat":2.910589},
        {"sembol":"TLY","tarih":"2026-06-16","fiyat":6449.186448},
        {"sembol":"TP2","tarih":"2026-06-16","fiyat":1.994665},
        {"sembol":"PHE","tarih":"2026-06-17","fiyat":3.52699},
        {"sembol":"PRY","tarih":"2026-06-17","fiyat":2.914402},
        {"sembol":"TLY","tarih":"2026-06-17","fiyat":6523.1441},
        {"sembol":"TP2","tarih":"2026-06-17","fiyat":1.997203},
        {"sembol":"PHE","tarih":"2026-06-18","fiyat":3.563461},
        {"sembol":"PRY","tarih":"2026-06-18","fiyat":2.918355},
        {"sembol":"TLY","tarih":"2026-06-18","fiyat":6493.191364},
        {"sembol":"TP2","tarih":"2026-06-18","fiyat":1.999455},
    ]

    if request.method == "POST":
        key = request.form.get("key","")
        if not IMPORT_KEY or key != IMPORT_KEY:
            flash("Import key hatalı.", "error")
            return redirect(url_for("import_fiyatlar"))

        eklenen = 0
        with get_db() as conn:
            for f in excel_fiyatlar:
                conn.execute("""
                    INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat)
                    VALUES (?,?,?)
                """, (f["sembol"], f["tarih"], f["fiyat"]))
                eklenen += 1

        flash(f"✅ {eklenen} fiyat kaydı yüklendi!", "success")
        return redirect(url_for("fiyatlar"))

    return render_template("import_fiyatlar.html", count=len(excel_fiyatlar))

@app.route("/api/portfoy")
@login_required
def api_portfoy():
    portfoy = hesapla_portfoy(session["user_id"])
    return jsonify(portfoy)

@app.route("/api/fiyat-guncelle-manuel", methods=["POST"])
@login_required
def fiyat_guncelle_manuel():
    """Dashboard butonu ile anlık fiyat güncelleme — oturum açmış kullanıcı için."""
    with get_db() as conn:
        tum = conn.execute("SELECT DISTINCT sembol, tur FROM islemler WHERE user_id=?",
                           (session["user_id"],)).fetchall()
    fon_sembolleri  = [r["sembol"] for r in tum if r["tur"] == "FON"]
    hisse_sembolleri = [r["sembol"] for r in tum if r["tur"] in ("ABD", "BIST", "HISSE")]
    tur_map = {r["sembol"]: r["tur"] for r in tum}

    # ÖNCE hızlı olan ABD/BIST (Yahoo), SONRA yavaş TEFAS fonları: fon çekimi TEFAS'ın
    # 11sn/istek sınırı yüzünden dakikalarca sürebiliyor; bağlantı kopsa bile hisseler
    # çoktan kaydedilmiş olsun.
    basarili = 0
    kaynaklar, hatalar = [], []
    for fon_l, hisse_l in (([], hisse_sembolleri), (fon_sembolleri, [])):
        if not fon_l and not hisse_l:
            continue
        sonuc = fetch_all_prices(fon_l, hisse_l, tur_map=tur_map)
        for sembol, tarih, fiyat in sonuc.get("prices", []):
            with get_db() as conn:
                conn.execute("""
                    INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat)
                    VALUES (?,?,?)
                """, (sembol, tarih, fiyat))
            basarili += 1
        kaynaklar.append(sonuc.get("method", "?"))
        if sonuc.get("errors"):
            hatalar.append(sonuc["errors"])

    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.execute("INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
                     (simdi, "Manuel-Dashboard",
                      f"{basarili} fiyat. " + "; ".join(hatalar)))

    return jsonify({"ok": True, "guncellenen": basarili, "kaynak": " | ".join(kaynaklar) or "?",
                     "hatalar": "; ".join(hatalar)})


@app.route("/cron/guncelle")
def cron_guncelle():
    """
    Render Cron Job bu endpoint'i çağırır.
    CRON_KEY env var ile korunur.
    """
    import os
    key = request.args.get("key","")
    if key != os.environ.get("CRON_KEY",""):
        return "yetkisiz", 403

    with get_db() as conn:
        tum = conn.execute("SELECT DISTINCT sembol, tur FROM islemler").fetchall()

    fon_sembolleri  = [r["sembol"] for r in tum if r["tur"] == "FON"]
    hisse_sembolleri = [r["sembol"] for r in tum if r["tur"] in ("ABD", "BIST", "HISSE")]
    tur_map = {r["sembol"]: r["tur"] for r in tum}

    sonuc = fetch_all_prices(fon_sembolleri, hisse_sembolleri, tur_map=tur_map)

    basarili = 0
    for sembol, tarih, fiyat in sonuc.get("prices", []):
        with get_db() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat)
                VALUES (?,?,?)
            """, (sembol, tarih, fiyat))
        basarili += 1

    # Fon fiyat geçmişindeki boşlukları kapat: her fon için son 10 günün TEFAS fiyatlarını
    # çek (tek istek/fon) ve eksik günleri ekle. Günlük getiri bu geçmişe bağlı.
    from price_fetcher import tefas_aralik_cek
    from datetime import date as _date, timedelta as _td
    _bugun = datetime.now(ZoneInfo("Europe/Istanbul")).date()
    _gecmis_eklenen, _gecmis_hata = 0, []
    for _fon in fon_sembolleri:
        try:
            _aralik = tefas_aralik_cek(_fon, _bugun - _td(days=10), _bugun)
            with get_db() as conn:
                for _t, _f in (_aralik or {}).items():
                    _cur = conn.execute(
                        "INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                        (_fon, str(_t), _f))
                    _gecmis_eklenen += _cur.rowcount if _cur.rowcount and _cur.rowcount > 0 else 0
        except Exception as e:
            _gecmis_hata.append(f"{_fon}: {e}")

    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.execute("""
            INSERT INTO price_fetch_log (tarih, sonuc, detay)
            VALUES (?,?,?)
        """, (simdi, sonuc.get("method","?"),
              f"{basarili} fiyat güncellendi (cron). {sonuc.get('errors','')} "
              f"Fon geçmişi: {_gecmis_eklenen} eksik gün eklendi"
              + (f", hatalar: {'; '.join(_gecmis_hata)}" if _gecmis_hata else "")))

    # Fon İçerik Analizi sayfasındaki TEFAS getiri cache'ini de tazele.
    # TEFAS dakikada 6 istekle sınırlı olduğu için fon başına ~55 saniye aralıklarla
    # yapılıyor — birkaç fonda bile toplam süre kolayca birkaç dakikayı buluyor ve bu,
    # cron-job.org'un HTTP zaman aşımını (görüldüğü üzere "Failed: timeout") aşıyor.
    # Bu yüzden ayrı bir arka plan thread'inde çalıştırılıyor: cron-job.org hızlı bir
    # 200 OK alıyor, TEFAS taraması ise Fly.io makinesinde arkaplanda devam ediyor.
    # ?force_getiri=1 ile tazelik (staleness) kontrolü atlanır, tüm fonlar sıfırdan çekilir.
    zorla = request.args.get("force_getiri") == "1"

    def _arka_planda_getiri_tazele(zorla_flag):
        try:
            for fon_kod in fon_tum_kompozisyonlari_getir():
                try:
                    fon_getiri_yenile(fon_kod, max_yas_saat=(0 if zorla_flag else 20))
                except Exception:
                    pass
        except Exception:
            pass

    import threading
    threading.Thread(target=_arka_planda_getiri_tazele, args=(zorla,), daemon=True).start()

    return f"OK: {basarili} fiyat güncellendi. {sonuc.get('method')}. Fon getiri taraması arka planda başladı.", 200


@app.route("/cron/abd-guncelle")
def cron_abd_guncelle():
    """Sadece Borsa USA (ABD) hisse fiyatlarini gunceller. Hafta ici her gece
    saat 01:00'de (Europe/Istanbul) GitHub Actions'taki zamanlanmis is akisi
    bu endpoint'i cagirir — boylece ABD borsasi kapanisindan hemen sonra
    fiyatlar cekilmis olur ve dashboard'daki gunluk getiri 0 gorunmez.
    CRON_KEY env var ile korunur."""
    import os
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    with get_db() as conn:
        tum = conn.execute("SELECT DISTINCT sembol, tur FROM islemler WHERE tur='ABD'").fetchall()

    abd_sembolleri = [r["sembol"] for r in tum]
    tur_map = {r["sembol"]: r["tur"] for r in tum}

    sonuc = fetch_all_prices([], abd_sembolleri, tur_map=tur_map)

    basarili = 0
    for sembol, tarih, fiyat in sonuc.get("prices", []):
        with get_db() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat)
                VALUES (?,?,?)
            """, (sembol, tarih, fiyat))
        basarili += 1

    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.execute("""
            INSERT INTO price_fetch_log (tarih, sonuc, detay)
            VALUES (?,?,?)
        """, (simdi, sonuc.get("method", "?"),
              f"{basarili} ABD hissesi güncellendi (gece cron). {sonuc.get('errors', '')}"))

    return f"OK: {basarili} ABD hissesi güncellendi. {sonuc.get('method')}", 200


@app.route("/fiyatlar/gecmis-yukle")
@login_required
def fiyatlar_gecmis_yukle():
    """CRON_KEY gerektirmeyen, tek bir sembol için istenen tarih aralığındaki
    TEFAS fiyat geçmişini fiyat_gecmisi tablosuna dolduran kısayol.
    ?sembol=KHA&baslangic=2025-10-31 (bitis verilmezse bugün)."""
    sembol = (request.args.get("sembol") or "").strip().upper()
    baslangic_str = request.args.get("baslangic", "")
    bitis_str = request.args.get("bitis", "")

    if not sembol or not baslangic_str:
        flash("?sembol= ve ?baslangic= (YYYY-MM-DD) parametreleri gerekli.", "error")
        return redirect(url_for("fiyatlar"))

    try:
        baslangic = datetime.strptime(baslangic_str, "%Y-%m-%d").date()
    except ValueError:
        flash("Geçersiz başlangıç tarihi, YYYY-MM-DD formatında olmalı.", "error")
        return redirect(url_for("fiyatlar"))
    bitis = date.today()
    if bitis_str:
        try:
            bitis = datetime.strptime(bitis_str, "%Y-%m-%d").date()
        except ValueError:
            pass

    # NOT: Bilerek arka plan thread'i KULLANMIYORUZ — Fly.io makinesi istek bittikten
    # sonra trafik yoksa kısa sürede askıya alınabiliyor ve arka plan thread'i
    # tamamlanmadan öldürülüyor (önceki denemede olan buydu). Bağlantıyı açık
    # tutup senkron çalışmak, TEFAS'ın 11sn/istek hız sınırı nedeniyle uzun
    # sürebilir (10 günlük parça ~2 dk) ama makineyi canlı tutar.
    tum_veriler = fetch_fon_aralik([sembol], baslangic, bitis)
    eklenen = 0
    with get_db() as conn:
        for (s, tarih_str), fiyat in tum_veriler.items():
            conn.execute(
                "INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                (s, tarih_str, fiyat))
            eklenen += 1
        simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
            (simdi, "Manuel-Gecmis-Yukle", f"{sembol}: {eklenen} gün ({baslangic}–{bitis})"))

    if eklenen:
        flash(f"✅ {sembol}: {baslangic}–{bitis} arası {eklenen} günlük fiyat yüklendi.", "success")
    else:
        flash(f"❌ {sembol} için {baslangic}–{bitis} aralığında TEFAS'tan hiç veri gelmedi.", "error")
    return redirect(url_for("fiyatlar"))


@app.route("/cron/backfill")
def cron_backfill():
    """Backfill — fon başına tek API çağrısıyla 60 günlük veri çeker."""
    import os, time as tm
    from price_fetcher import fetch_fon_aralik
    from datetime import date, timedelta

    key = request.args.get("key","")
    if key != os.environ.get("CRON_KEY",""):
        return "yetkisiz", 403

    with get_db() as conn:
        fon_sembolleri = list(set(r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE tur=\'FON\'").fetchall()))

    if not fon_sembolleri:
        return "Fon yok", 200

    bugun_d = date.today()
    baslangic = bugun_d - timedelta(days=60)

    # Tek API çağrısıyla tüm aralığı çek (fon başına ~2-3 istek)
    tum_veriler = fetch_fon_aralik(fon_sembolleri, baslangic, bugun_d)

    eklenen = 0
    log_lines = [f"Fon: {fon_sembolleri}, {baslangic} - {bugun_d}"]

    for (sembol, tarih_str), fiyat in sorted(tum_veriler.items()):
        with get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                (sembol, tarih_str, fiyat))
        eklenen += 1
        log_lines.append(f"OK {sembol} {tarih_str}: {fiyat}")

    simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        conn.execute("INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
                     (simdi, "Backfill-TEFAS", f"{eklenen} fiyat dolduruldu (60 gun)"))

    return "\n".join(log_lines), 200


if __name__ == "__main__":
    init_db()
    app.run(debug=True)

# ── Sembol Arama ──────────────────────────────────────────────────────────────

# ── Getiri Kıyaslama ─────────────────────────────────────────────────────────

@app.route("/fon-icerik")
@login_required
def fon_icerik():
    veri = fon_icerik_hesapla()
    user_id = session["user_id"]
    with get_db() as conn:
        adet_rows = conn.execute(
            "SELECT fon_kod, adet FROM fon_icerik_adet WHERE user_id=?", (user_id,)
        ).fetchall()
    adet_map = {r["fon_kod"]: r["adet"] for r in adet_rows}
    # İşlemler'deki gerçek net adet HER ZAMAN öncelikli — elle kaydedilmiş eski/yanlış
    # bir değer varsa bile üzerine yazar. Manuel kayıt sadece İşlemler'de hiç kaydı
    # olmayan (varsayımsal) fonlar için yedek olarak kalır.
    try:
        for p in hesapla_portfoy(user_id, "Hepsi"):
            if p["tur"] == "FON" and p.get("kalan_adet"):
                adet_map[p["sembol"]] = round(p["kalan_adet"], 4)
    except Exception:
        pass
    hesaplayici = fon_icerik_getiri_hesaplayici_olustur(veri, adet_map)
    return render_template("fon_icerik.html", fonlar=veri, hesaplayici=hesaplayici)


def fon_icerik_getiri_hesaplayici_olustur(veri, adet_map):
    """Kullanıcının girdiği adetlere göre her fonun o anki % ve TL getirisini hesaplar."""
    satirlar = []
    toplam_deger = 0.0
    toplam_getiri_tl = 0.0
    for fon_kod, fon in veri.items():
        adet = adet_map.get(fon_kod, 0) or 0
        son_fiyat = get_son_fiyat(fon_kod)
        getiri_pct = fon.get("toplam_katki")
        mevcut_deger = (adet * son_fiyat) if (adet and son_fiyat) else 0.0
        getiri_tl = (mevcut_deger * getiri_pct / 100.0) if (mevcut_deger and getiri_pct is not None) else 0.0
        toplam_deger += mevcut_deger
        toplam_getiri_tl += getiri_tl
        satirlar.append({
            "fon_kod": fon_kod, "ad_gosterim": fon.get("ad_gosterim"),
            "adet": adet, "son_fiyat": son_fiyat, "getiri_pct": getiri_pct,
            "mevcut_deger": mevcut_deger, "getiri_tl": getiri_tl,
        })
    toplam_getiri_pct = (toplam_getiri_tl / toplam_deger * 100.0) if toplam_deger else None
    return {
        "satirlar": satirlar,
        "toplam_deger": toplam_deger,
        "toplam_getiri_tl": toplam_getiri_tl,
        "toplam_getiri_pct": toplam_getiri_pct,
    }


@app.route("/fon-icerik/adet-kaydet", methods=["POST"])
@login_required
def fon_icerik_adet_kaydet():
    """Bir fon için manuel girilen adedi kaydeder ve o fonun/toplamın güncel
    getiri hesabını döner (sayfa yeniden yüklenmeden anlık gösterim için)."""
    user_id = session["user_id"]
    veri_json = request.json or {}
    fon_kodu = (veri_json.get("fon_kodu") or "").strip().upper()
    if not fon_kodu:
        return jsonify({"basarili": False, "hata": "Fon kodu gerekli."}), 400
    try:
        adet = float(str(veri_json.get("adet", 0)).replace(",", "."))
    except (TypeError, ValueError):
        return jsonify({"basarili": False, "hata": "Geçersiz adet."}), 400

    with get_db() as conn:
        conn.execute("""
            INSERT INTO fon_icerik_adet (user_id, fon_kod, adet) VALUES (?,?,?)
            ON CONFLICT(user_id, fon_kod) DO UPDATE SET adet=excluded.adet
        """, (user_id, fon_kodu, adet))
        adet_rows = conn.execute(
            "SELECT fon_kod, adet FROM fon_icerik_adet WHERE user_id=?", (user_id,)
        ).fetchall()
    adet_map = {r["fon_kod"]: r["adet"] for r in adet_rows}
    veri = fon_icerik_hesapla()
    hesaplayici = fon_icerik_getiri_hesaplayici_olustur(veri, adet_map)
    return jsonify({"basarili": True, "hesaplayici": hesaplayici})


@app.route("/api/fon-icerik-guncelle")
@login_required
def api_fon_icerik_guncelle():
    # Not: TEFAS getiri verisi burada YENİLENMİYOR — TEFAS dakikada 6 istekle
    # sınırlı, 4 fon × 5 istek anlık düğmeye sığmıyor (bkz. cron_guncelle).
    # Bu buton sadece hisse fiyatlarını (Yahoo) günceller, çok daha hızlı.
    veri = fon_icerik_hesapla()
    return jsonify(veri)


@app.route("/fon-icerik/tefas-sayfa-debug")
def fon_icerik_tefas_sayfa_debug():
    """Geçici tanılama uç noktası: TEFAS'ın fon-detayli-analiz sayfasının ham HTML'ini
    çeker (bu sayfa Next.js ile render ediliyor, veriler HTML içine gömülü JSON olarak
    geliyor). Risk Değeri/Valör gibi alanların bu gömülü JSON'da olup olmadığını görmek
    için. CRON_KEY ile korunur."""
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    import requests as _req
    fon_kodu = (request.args.get("fon") or "YHZ").strip().upper()
    try:
        r = _req.get(
            f"https://www.tefas.gov.tr/tr/fon-detayli-analiz/{fon_kodu}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/146.0.0.0 Safari/537.36"},
            timeout=15,
        )
        html = r.text
        # "risk" ve "valör" gecen JSON parcalarini bulmaya calis (kucuk harfe cevirip ara)
        import re as _re
        ilgili_parcalar = []
        for anahtar in ["risk", "valör", "valor", "riskDeger", "islemSaat", "emirSaat"]:
            for m in _re.finditer(_re.escape(anahtar), html, _re.IGNORECASE):
                baslangic = max(0, m.start() - 80)
                bitis = min(len(html), m.end() + 80)
                ilgili_parcalar.append(html[baslangic:bitis])
        return jsonify({
            "fon_kodu": fon_kodu,
            "http_status": r.status_code,
            "html_uzunluk": len(html),
            "ilgili_parcalar_orn": ilgili_parcalar[:15],
            "html_ilk_2000": html[:2000],
        })
    except Exception as e:
        return jsonify({"hata": str(e)}), 200


@app.route("/fon-icerik/kap-pdr-ornek-debug")
@login_required
def fon_icerik_kap_pdr_ornek_debug():
    """Geçici tanılama: belirli bir tarih aralığındaki bildirimleri hem varsayılan hem de
    disclosureClass=DG filtresiyle çeker, 'Portföy Dağılım Raporu' var mı diye bakar ve
    varsayılan sorguda hangi disclosureClass/subject değerlerinin geldiğini listeler."""
    import requests as req

    baslangic = request.args.get("from", (date.today() - timedelta(days=5)).isoformat())
    bitis = request.args.get("to", date.today().isoformat())
    sonuc = {"aralik": [baslangic, bitis]}

    def _sorgula(ek_alanlar=None):
        body = {"fromDate": baslangic, "toDate": bitis, "mkkMemberOidList": [], "subjectList": []}
        if ek_alanlar:
            body.update(ek_alanlar)
        r = req.post(
            f"{kap_client.KAP_BASE}/tr/api/disclosure/members/byCriteria",
            json=body, headers=kap_client.KAP_HEADERS, timeout=25
        )
        if r.status_code != 200:
            return None, f"status {r.status_code}: {r.text[:300]}"
        data = r.json()
        if not isinstance(data, list):
            return None, f"beklenmeyen tip: {str(data)[:300]}"
        return data, None

    varsayilan, hata1 = _sorgula()
    if hata1:
        sonuc["varsayilan_hata"] = hata1
    else:
        sonuc["varsayilan_toplam"] = len(varsayilan)
        sonuc["varsayilan_pdr_sayisi"] = sum(1 for d in varsayilan if "portföy dağılım raporu" in (d.get("subject") or "").lower())
        sonuc["varsayilan_disclosureClass_dagilimi"] = {}
        for d in varsayilan:
            dc = d.get("disclosureClass", "?")
            sonuc["varsayilan_disclosureClass_dagilimi"][dc] = sonuc["varsayilan_disclosureClass_dagilimi"].get(dc, 0) + 1
        if varsayilan:
            sonuc["ornek_ilk_kayit_tum_alanlar"] = varsayilan[0]

    dg, hata2 = _sorgula({"disclosureClass": "DG"})
    if hata2:
        sonuc["dg_hata"] = hata2
    else:
        sonuc["dg_toplam"] = len(dg)
        pdr_dg = [d for d in dg if "portföy dağılım raporu" in (d.get("subject") or "").lower()]
        sonuc["dg_pdr_sayisi"] = len(pdr_dg)
        sonuc["dg_pdr_ornekler"] = pdr_dg[:6]

    return jsonify(sonuc)


@app.route("/fon-icerik/kap-oid-debug")
@login_required
def fon_icerik_kap_oid_debug():
    """Geçici tanılama: fon kodunun KAP'ta hangi mkkMemberOid'e eşlendiğini ve
    o üye için son 90 gündeki TÜM bildirim başlıklarını (konu filtresiz) gösterir.
    'Portföy Dağılım Raporu' bulunamayan fonlarda gerçek sebebi (yanlış OID, farklı
    başlık ifadesi, hiç bildirim yok vb.) görmek için kullanılır.
    ?oid=... verilirse kap_fon_oid_bul atlanır, doğrudan o OID ile bildirimler çekilir
    (elle bulunan doğru OID'i test etmek için).
    ?deneme_uclari=1 verilirse fon-arama için olası KAP endpoint'leri de denenir."""
    import requests as req

    fon_kodu = (request.args.get("fon") or "").strip().upper()
    if not fon_kodu:
        return jsonify({"hata": "?fon=KOD gerekli"}), 400

    elle_oid = request.args.get("oid")
    if elle_oid:
        oid, unvan, oid_debug = elle_oid, "(elle verildi)", None
    else:
        oid, unvan, oid_debug = kap_client.kap_fon_oid_bul(fon_kodu)
    sonuc = {"fon_kodu": fon_kodu, "oid": oid, "unvan": unvan, "oid_debug": oid_debug}

    if request.args.get("deneme_uclari"):
        adaylar = [
            f"/tr/api/fund/filter/{fon_kodu}",
            f"/tr/api/fundMember/filter/{fon_kodu}",
            f"/tr/api/yatirimFonu/filter/{fon_kodu}",
            f"/tr/api/YatirimFonlari/filter/{fon_kodu}",
            f"/tr/api/member/fundFilter/{fon_kodu}",
        ]
        sonuc["ucu_denemeleri"] = {}
        for yol in adaylar:
            try:
                rt = req.get(f"{kap_client.KAP_BASE}{yol}", headers=kap_client.KAP_HEADERS, timeout=8)
                sonuc["ucu_denemeleri"][yol] = {"status": rt.status_code, "body": rt.text[:300]}
            except Exception as e:
                sonuc["ucu_denemeleri"][yol] = {"hata": str(e)}

    if not elle_oid:
        try:
            r0 = req.get(f"{kap_client.KAP_BASE}/tr/api/member/filter/{fon_kodu}", headers=kap_client.KAP_HEADERS, timeout=10)
            sonuc["member_filter_status"] = r0.status_code
            sonuc["member_filter_raw"] = r0.json() if r0.status_code == 200 else r0.text[:500]
        except Exception as e:
            sonuc["member_filter_hata"] = str(e)

    if oid:
        body = {
            "fromDate": (date.today() - timedelta(days=90)).isoformat(),
            "toDate": date.today().isoformat(),
            "mkkMemberOidList": [oid],
            "subjectList": [],
        }
        try:
            r = req.post(
                f"{kap_client.KAP_BASE}/tr/api/disclosure/members/byCriteria",
                json=body, headers=kap_client.KAP_HEADERS, timeout=15
            )
            sonuc["disclosure_status"] = r.status_code
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    sonuc["disclosure_sayisi"] = len(data)
                    sonuc["ornekler"] = [
                        {"subject": d.get("subject"), "publishDate": d.get("publishDate"), "disclosureIndex": d.get("disclosureIndex")}
                        for d in sorted(data, key=lambda d: d.get("publishDate", ""), reverse=True)[:25]
                    ]
                else:
                    sonuc["disclosure_sayisi"] = "beklenmeyen tip"
        except Exception as e:
            sonuc["disclosure_hata"] = str(e)

    return jsonify(sonuc)


@app.route("/fon-icerik/ybf-debug")
def fon_icerik_ybf_debug():
    """Geçici tanılama uç noktası: fonun 'Yatırımcı Bilgi Formu' bildirimini KAP'ta
    OID-bazlı (mkkMemberOidList ile filtrelenmiş, 2000 kayıt limitine çarpmayan)
    aramayla bulur, PDF'ini indirir ve ham metnini döner. CRON_KEY ile korunur."""
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    fon_kodu = (request.args.get("fon") or "YHZ").strip().upper()

    oid, unvan, oid_debug = kap_client.kap_fon_oid_bul(fon_kodu)
    if not oid:
        return jsonify({"basarili": False, "hata": "OID bulunamadı", "debug": oid_debug})

    disclosure_index, publish_date = kap_client.kap_son_portfoy_raporu_bul(
        oid, gun_araligi=3650, konu_metni="yatırımcı bilgi formu"
    )
    if not disclosure_index:
        return jsonify({"basarili": False, "hata": "Bildirim bulunamadı (OID bulundu ama YBF bildirimi yok)", "oid": oid, "unvan": unvan})

    obj_id = kap_client.kap_pdf_obj_id_bul(disclosure_index)
    if not obj_id:
        return jsonify({"basarili": False, "hata": "PDF eki bulunamadı", "disclosure_index": disclosure_index})

    try:
        pdf_bytes = kap_client.kap_pdf_indir(obj_id, disclosure_index)
    except Exception as e:
        return jsonify({"basarili": False, "hata": f"PDF indirilemedi: {e}"})

    import pdfplumber, io
    metin = ""
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for sayfa in pdf.pages[:3]:
                metin += (sayfa.extract_text() or "") + "\n---SAYFA SONU---\n"
    except Exception as e:
        return jsonify({"basarili": False, "hata": f"PDF ayrıştırılamadı: {e}"})

    return jsonify({
        "basarili": True,
        "fon_kodu": fon_kodu,
        "oid": oid,
        "unvan": unvan,
        "disclosure_index": disclosure_index,
        "publish_date": publish_date,
        "ham_metin_ilk_3_sayfa": metin,
    })


@app.route("/fon-icerik/tefas-ham-veri")
def fon_icerik_tefas_ham_veri():
    """Geçici tanılama uç noktası: TEFAS'ın fonGnlBlgSiraliGetir API'sinin bir fon
    için döndürdüğü TAM ham JSON satırını gösterir. Amaç: risk değeri, valör,
    son emir saati gibi FON_DETAY_BILGI'de elle tuttuğumuz alanların TEFAS API'sinde
    zaten mevcut olup olmadığını görmek — eğer varsa bu bilgileri otomatik çekecek
    şekilde koda geçebiliriz, artık her yeni fon için elle KAP'a bakmamıza gerek
    kalmaz. CRON_KEY ile korunur."""
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    import requests as _req
    from price_fetcher import TEFAS_URL, HEADERS, son_is_gunu, _tefas_hiz_sinirla
    fon_kodu = (request.args.get("fon") or "TLY").strip().upper()
    bugun = son_is_gunu()
    bas = bugun - timedelta(days=6)

    body = {
        "fonTipi": "YAT", "fonKodu": fon_kodu,
        "aramaMetni": fon_kodu, "fonTurKod": None,
        "fonGrubu": None, "sfonTurKod": None,
        "fonTurAciklama": None, "kurucuKod": None,
        "basTarih": bas.strftime("%Y%m%d"),
        "bitTarih": bugun.strftime("%Y%m%d"),
        "basSira": 1, "bitSira": 100000,
        "dil": "TR", "sFonTurKod": "",
        "fonKod": "", "fonGrup": "", "fonUnvanTip": "",
    }
    try:
        _tefas_hiz_sinirla()
        r = _req.post(TEFAS_URL, json=body, headers=HEADERS, timeout=15)
        data = r.json() if r.status_code == 200 else None
        ilk_satir = (data or {}).get("resultList", [{}])[0] if data and data.get("resultList") else None
        return jsonify({
            "fon_kodu": fon_kodu,
            "http_status": r.status_code,
            "tam_alan_listesi": list(ilk_satir.keys()) if ilk_satir else None,
            "ham_satir": ilk_satir,
        })
    except Exception as e:
        return jsonify({"hata": str(e)}), 200


@app.route("/fon-icerik/getiri-debug")
def fon_icerik_getiri_debug():
    """Geçici tanılama uç noktası: TEFAS getiri hesaplamasının hangi pencerede
    (1 ay/3 ay/6 ay/1 yıl) neden boş/başarısız döndüğünü tek tek görmek için.
    CRON_KEY ile korunur (login gerektirmez, ben de kontrol edebileyim diye)."""
    key = request.args.get("key", "")
    if key != os.environ.get("CRON_KEY", ""):
        return "yetkisiz", 403

    import requests as _req
    from price_fetcher import TEFAS_URL, HEADERS, son_is_gunu, _tefas_hiz_sinirla
    fon_kodu = (request.args.get("fon") or "TLY").strip().upper()
    bugun = son_is_gunu()

    def ham_sorgu(hedef_tarih, pencere_gun=4):
        bas = hedef_tarih - timedelta(days=pencere_gun)
        bit = min(hedef_tarih + timedelta(days=pencere_gun), bugun)
        body = {
            "fonTipi": "YAT", "fonKodu": fon_kodu,
            "aramaMetni": fon_kodu, "fonTurKod": None,
            "fonGrubu": None, "sfonTurKod": None,
            "fonTurAciklama": None, "kurucuKod": None,
            "basTarih": bas.strftime("%Y%m%d"),
            "bitTarih": bit.strftime("%Y%m%d"),
            "basSira": 1, "bitSira": 100000,
            "dil": "TR", "sFonTurKod": "",
            "fonKod": "", "fonGrup": "", "fonUnvanTip": "",
        }
        _tefas_hiz_sinirla()
        try:
            r = _req.post(TEFAS_URL, json=body, headers=HEADERS, timeout=10)
            return {
                "aralik": f"{bas} - {bit}",
                "http_status": r.status_code,
                "result_list_uzunluk": len(r.json().get("resultList", [])) if r.status_code == 200 else None,
                "yanit_ilk_300": r.text[:300],
            }
        except Exception as e:
            return {"aralik": f"{bas} - {bit}", "istek_hata": str(e)}

    noktalar = {
        "bugun": bugun,
        "getiri_1ay_-30gun": bugun - timedelta(days=30),
        "getiri_3ay_-90gun": bugun - timedelta(days=90),
        "getiri_6ay_-180gun": bugun - timedelta(days=180),
        "getiri_1yil_-365gun": bugun - timedelta(days=365),
    }
    pencere_sonuclari = {etiket: ham_sorgu(tarih) for etiket, tarih in noktalar.items()}

    # DB'deki mevcut cache durumu da görünsün
    with get_db() as conn:
        cache_satiri = conn.execute(
            "SELECT * FROM fon_getiri_cache WHERE fon_kod = ?", (fon_kodu,)
        ).fetchone()

    return jsonify({
        "fon_kodu": fon_kodu,
        "bugun": str(bugun),
        "pencere_sonuclari": pencere_sonuclari,
        "db_cache_kaydi": dict(cache_satiri) if cache_satiri else None,
    })


def fon_adi_formatla(ad, kod):
    """Fon adının sonuna, zaten yoksa ' (KOD)' ekler — örn. 'İş Portföy ... (TTE)' formatı."""
    ad = (ad or kod).strip()
    if ad.upper() == kod.upper() or not ad:
        return f"{kod} Portföyü ({kod})"
    if ad.rstrip().upper().endswith(f"({kod.upper()})"):
        return ad
    return f"{ad} ({kod})"


_FON_ADI_GERESIZ_EK_RE = re.compile(r"\s*\(HİSSE SENEDİ YOĞUN FON\)\s*$", re.IGNORECASE)


def fon_adi_kod_tekrarsiz(ad, kod):
    """Kart başlığında 'KOD — İsim' gösterimi için, ismin başındaki/sonundaki
    kod tekrarını ve uzun '(HİSSE SENEDİ YOĞUN FON)' ekini temizler
    (örn. 'TLY Portföyü (TLY)' -> 'Portföyü')."""
    ad = (ad or "").strip()
    kod_u = kod.upper()
    if ad.upper().endswith(f"({kod_u})"):
        ad = ad[: -(len(kod) + 2)].strip()
    ad = _FON_ADI_GERESIZ_EK_RE.sub("", ad).strip()
    if ad.upper().startswith(kod_u):
        kalan = ad[len(kod):]
        if not kalan or kalan[0] in "-: —–":
            ad = kalan.lstrip("-: —–").strip()
    return ad or kod


@app.route("/fon-icerik/getiri-yenile")
@login_required
def fon_icerik_getiri_yenile_route():
    """TEFAS getiri cache'ini tazeler — ama TEFAS dakikada 6 istekle sınırlı ve her
    fon 7 ayrı istek gerektirdiği için (Hafta/1Ay/3Ay/6Ay/1Yıl/Yılbaşı/Son Fiyat),
    ~6 fon bile en az 7-8 dakika sürer ve tek isteği bloke eder. Bu yüzden burada
    ZORLA değil, normal bayatlama eşiğiyle (4 saat) çağrılır — zaten güncel fonlar
    anında atlanır, sadece gerçekten bayat olanlar TEFAS'a gider.
    Sıralama: en eski/hiç güncellenmemiş fon EN BAŞA alınır — bağlantı zaman
    aşımına uğrarsa (mobil ağ, uzun süren istek) en çok ihtiyacı olan fon zaten
    işlenmiş olur; sürekli aynı fonun (örn. hep en sonda kalan) hiç sırası
    gelmemesi engellenir."""
    fon_kodlari = list(fon_tum_kompozisyonlari_getir())
    with get_db() as conn:
        zaman_satirlari = conn.execute(
            "SELECT fon_kod, guncelleme_tarihi FROM fon_getiri_cache"
        ).fetchall()
    guncelleme_map = {r["fon_kod"]: r["guncelleme_tarihi"] for r in zaman_satirlari}
    # Hiç kaydı olmayanlar (None) en eski kabul edilip en başa gelsin diye "" kullanılır.
    fon_kodlari.sort(key=lambda k: guncelleme_map.get(k) or "")

    guncellenen = 0
    for fon_kod in fon_kodlari:
        try:
            fon_getiri_yenile(fon_kod, max_yas_saat=4)
            guncellenen += 1
        except Exception:
            pass
    flash(f"✅ TEFAS getiri verisi kontrol edildi ({guncellenen} fon; sadece bayat olanlar yeniden çekildi).", "success")
    return redirect(url_for("fon_icerik"))


@app.route("/fon-icerik/ad-duzelt")
@login_required
def fon_icerik_ad_duzelt():
    """Fon İçerik'teki bir fonun görünen adını (fon_ad) düzeltmek için kısayol.
    ?kod=KHA&ad=Yeni%20Ad şeklinde kullanılır."""
    fon_kodu = (request.args.get("kod") or "").strip().upper()
    yeni_ad = (request.args.get("ad") or "").strip()
    if not fon_kodu or not yeni_ad:
        flash("?kod= ve ?ad= parametreleri gerekli.", "error")
        return redirect(url_for("fon_icerik"))
    with get_db() as conn:
        conn.execute("UPDATE fon_kompozisyon SET fon_ad=? WHERE fon_kod=?", (yeni_ad, fon_kodu))
    flash(f"✅ {fon_kodu} adı güncellendi: {yeni_ad}", "success")
    return redirect(url_for("fon_icerik"))


@app.route("/fon-icerik/sira-kaydet", methods=["POST"])
@login_required
def fon_icerik_sira_kaydet():
    """Kullanıcının sürükle-bırak veya ok tuşlarıyla belirlediği kart sırasını kaydeder.
    Body: {"sira": ["TLY", "PHE", "PBR", ...]} — listedeki index sıra numarası olur."""
    veri = request.json or {}
    sira_listesi = veri.get("sira")
    if not isinstance(sira_listesi, list) or not sira_listesi:
        return jsonify({"basarili": False, "hata": "Geçersiz sıra listesi."}), 400

    with get_db() as conn:
        for i, fon_kodu in enumerate(sira_listesi):
            fon_kodu = (fon_kodu or "").strip().upper()
            if not fon_kodu:
                continue
            conn.execute(
                "INSERT INTO fon_bilgi (fon_kod, sira) VALUES (?, ?) "
                "ON CONFLICT(fon_kod) DO UPDATE SET sira=excluded.sira",
                (fon_kodu, i),
            )

    return jsonify({"basarili": True})


@app.route("/fon-icerik/fon-sil", methods=["POST"])
@login_required
def fon_icerik_fon_sil():
    """Bir fonu Fon İçerik Analizi sayfasından kaldırır. Hardcoded (FON_ICERIK)
    fonlar için fon_silinen tablosuna işaretlenir; KAP/PDF ile DB'ye eklenmiş
    fonlar için ayrıca fon_kompozisyon satırları da silinir."""
    fon_kodu = (request.json or {}).get("fon_kodu", "").strip().upper()
    if not fon_kodu:
        return jsonify({"basarili": False, "hata": "Fon kodu boş olamaz."}), 400

    tum_fonlar = fon_tum_kompozisyonlari_getir()
    if fon_kodu not in tum_fonlar:
        return jsonify({"basarili": False, "hata": "Fon bulunamadı."}), 404

    with get_db() as conn:
        conn.execute("DELETE FROM fon_kompozisyon WHERE fon_kod = ?", (fon_kodu,))
        conn.execute("DELETE FROM fon_bilgi WHERE fon_kod = ?", (fon_kodu,))
        conn.execute("DELETE FROM fon_getiri_cache WHERE fon_kod = ?", (fon_kodu,))
        conn.execute(
            "INSERT INTO fon_silinen (fon_kod) VALUES (?) "
            "ON CONFLICT(fon_kod) DO NOTHING",
            (fon_kodu,),
        )

    return jsonify({"basarili": True, "fon_kodu": fon_kodu})


@app.route("/fon-icerik/pdf-yukle", methods=["POST"])
@login_required
def fon_icerik_pdf_yukle():
    """KAP'ta otomatik bulunamayan fonlar için: kullanıcı Portföy Dağılım Raporu
    PDF'ini elle yükler, biz ayrıştırıp doğrularız (KAP arama adımı hiç yok).
    Fon kodu artık kullanıcıya sorulmuyor — PDF'in başlığından otomatik tespit
    edilir; bulunamazsa dosya adından tahmin edilir."""
    dosya = request.files.get("pdf")
    if not dosya or not dosya.filename:
        return jsonify({"basarili": False, "hata": "PDF dosyası seçilmedi."}), 400

    try:
        pdf_bytes = dosya.read()
        hisseler, kap_toplam = kap_client.pdf_hisse_dagilimi_ayikla(pdf_bytes)
    except Exception as e:
        return jsonify({"basarili": False, "hata": f"PDF ayrıştırılamadı: {e}"}), 200

    if not hisseler:
        return jsonify({"basarili": False, "hata": "PDF'te 'HİSSE SENETLERİ' bölümü bulunamadı."}), 200

    # Fon kodunu manuel sormak yerine otomatik tespit et: önce PDF başlığından,
    # bulunamazsa dosya adından (uzantısız, ilk kelime) tahmin et.
    fon_kodu = (request.form.get("fon_kodu") or "").strip().upper()
    if not fon_kodu:
        try:
            fon_kodu = kap_client.pdf_fon_kodu_tespit_et(pdf_bytes) or ""
        except Exception:
            fon_kodu = ""
    if not fon_kodu:
        dosya_adi = re.sub(r"\.[^.]+$", "", dosya.filename or "")
        aday = re.split(r"[\s_\-.]+", dosya_adi.strip())
        aday = (aday[0] if aday else "").upper()
        if re.match(r"^[A-Z]{2,6}$", aday):
            fon_kodu = aday
    if not fon_kodu:
        return jsonify({
            "basarili": False,
            "hata": "Fon kodu PDF'ten otomatik tespit edilemedi. "
                    "Dosya adını fon koduyla başlayacak şekilde değiştirip (örn. TLY.pdf) tekrar deneyebilir misin?",
        }), 200

    hesaplanan_toplam = round(sum(a for _, a in hisseler), 2)
    dogrulandi = kap_toplam is not None and abs(hesaplanan_toplam - kap_toplam) < 0.5

    if not dogrulandi:
        return jsonify({
            "basarili": False,
            "hata": f"Ayrıştırma güvenilir çıkmadı (hesaplanan %{hesaplanan_toplam}, "
                    f"KAP'ın kendi toplamı %{kap_toplam if kap_toplam is not None else '—'}). "
                    f"Bu PDF'in sütun düzeni farklı olabilir — bana PDF'i chat'ten gönderirsen elle işlerim.",
        }), 200

    # Gerçek fon adını önce bilinen-doğru isimler sözlüğünden dene (KAP'ın canlı
    # araması bazı fonlarda güvenilmez sonuç dönüyor — örn. PBR); yoksa KAP'a sor.
    if fon_kodu in FON_ADI_BILINEN:
        kap_unvan = FON_ADI_BILINEN[fon_kodu]
    else:
        try:
            _, kap_unvan, _ = kap_client.kap_fon_oid_bul(fon_kodu)
        except Exception:
            kap_unvan = None
    fon_adi = fon_adi_formatla(kap_unvan, fon_kodu)

    with get_db() as conn:
        conn.execute("DELETE FROM fon_kompozisyon WHERE fon_kod = ?", (fon_kodu,))
        conn.execute("DELETE FROM fon_silinen WHERE fon_kod = ?", (fon_kodu,))
        for kod, agirlik in hisseler:
            conn.execute(
                "INSERT INTO fon_kompozisyon (fon_kod, fon_ad, hisse_kod, agirlik, donem) "
                "VALUES (?,?,?,?,?)",
                (fon_kodu, fon_adi, kod, agirlik, None),
            )

    guncel = fon_icerik_hesapla()
    return jsonify({
        "basarili": True,
        "fon_kodu": fon_kodu,
        "kap_toplam": kap_toplam,
        "hesaplanan_toplam": hesaplanan_toplam,
        "dogrulandi": dogrulandi,
        "fonlar": guncel,
    })


@app.route("/fon-icerik/kap-ile-ekle", methods=["POST"])
@login_required
def fon_icerik_kap_ile_ekle():
    """Sadece fon kodu girilerek fon ekleme: KAP'ta en son Portföy Dağılım
    Raporu'nu otomatik bulur, PDF'ini indirir ve ayrıştırır — elle PDF indirip
    yüklemeye gerek kalmaz. Bulunamazsa/doğrulanamazsa kullanıcıya PDF Yükle
    yolunu önerir."""
    fon_kodu = (request.form.get("fon_kodu") or "").strip().upper()
    if not fon_kodu:
        return jsonify({"basarili": False, "hata": "Fon kodu boş olamaz."}), 400

    try:
        sonuc = kap_client.kap_fon_kompozisyon_getir(fon_kodu)
    except Exception as e:
        return jsonify({"basarili": False, "hata": f"KAP sorgusu başarısız: {e}"}), 200

    if not sonuc.get("basarili"):
        hata = sonuc.get("hata", "Bilinmeyen hata.")
        return jsonify({"basarili": False, "hata": f"{hata} PDF'i elle indirip 'PDF Yükle' ile deneyebilirsin."}), 200

    if not sonuc.get("dogrulandi"):
        return jsonify({
            "basarili": False,
            "hata": f"Ayrıştırma güvenilir çıkmadı (hesaplanan %{sonuc.get('hesaplanan_toplam')}, "
                    f"KAP'ın kendi toplamı %{sonuc.get('kap_toplam') if sonuc.get('kap_toplam') is not None else '—'}). "
                    f"PDF'i elle indirip 'PDF Yükle' ile deneyebilirsin.",
        }), 200

    hisseler = sonuc["hisseler"]
    if fon_kodu in FON_ADI_BILINEN:
        kap_unvan = FON_ADI_BILINEN[fon_kodu]
    else:
        kap_unvan = sonuc.get("fon_adi")
    fon_adi = fon_adi_formatla(kap_unvan, fon_kodu)

    with get_db() as conn:
        conn.execute("DELETE FROM fon_kompozisyon WHERE fon_kod = ?", (fon_kodu,))
        conn.execute("DELETE FROM fon_silinen WHERE fon_kod = ?", (fon_kodu,))
        for kod, agirlik in hisseler:
            conn.execute(
                "INSERT INTO fon_kompozisyon (fon_kod, fon_ad, hisse_kod, agirlik, donem) "
                "VALUES (?,?,?,?,?)",
                (fon_kodu, fon_adi, kod, agirlik, sonuc.get("donem")),
            )

    guncel = fon_icerik_hesapla()
    return jsonify({
        "basarili": True,
        "fon_kodu": fon_kodu,
        "kap_toplam": sonuc.get("kap_toplam"),
        "hesaplanan_toplam": sonuc.get("hesaplanan_toplam"),
        "dogrulandi": sonuc.get("dogrulandi"),
        "fonlar": guncel,
    })


@app.route("/kiyaslama/kalem-sira-kaydet", methods=["POST"])
@login_required
def kiyaslama_kalem_sira_kaydet():
    """Bir portföy içindeki fonların sürükle-bırakla belirlenen sırasını kaydeder.
    Body: {"portfoy_id": 3, "sira": [12, 9, 15, ...]} — kalem id'leri, yeni sırayla."""
    user_id = session["user_id"]
    veri = request.json or {}
    try:
        portfoy_id = int(veri.get("portfoy_id"))
    except (TypeError, ValueError):
        return jsonify({"basarili": False, "hata": "Geçersiz portföy."}), 400
    sira_listesi = veri.get("sira")
    if not isinstance(sira_listesi, list) or not sira_listesi:
        return jsonify({"basarili": False, "hata": "Geçersiz sıra listesi."}), 400

    with get_db() as conn:
        p = conn.execute(
            "SELECT id FROM kiyaslama_portfoy WHERE id=? AND user_id=?", (portfoy_id, user_id)
        ).fetchone()
        if not p:
            return jsonify({"basarili": False, "hata": "Portföy bulunamadı."}), 404
        for i, kalem_id in enumerate(sira_listesi):
            try:
                kalem_id = int(kalem_id)
            except (TypeError, ValueError):
                continue
            conn.execute(
                "UPDATE kiyaslama_kalem SET sira=? WHERE id=? AND portfoy_id=?",
                (i, kalem_id, portfoy_id)
            )
    return jsonify({"basarili": True})


@app.route("/kiyaslama")
@login_required
def kiyaslama():
    user_id = session["user_id"]
    with get_db() as conn:
        portfoyler = conn.execute(
            "SELECT * FROM kiyaslama_portfoy WHERE user_id=? ORDER BY sira", (user_id,)
        ).fetchall()
        kalemler = {}
        for p in portfoyler:
            kalemler[p["id"]] = conn.execute(
                "SELECT * FROM kiyaslama_kalem WHERE portfoy_id=? ORDER BY sira, id", (p["id"],)
            ).fetchall()
    bugun_str = str(bugun())
    from datetime import datetime as _dt2, timedelta as _td2
    dun_str = (_dt2.now() - _td2(days=1)).strftime("%Y-%m-%d")
    with get_db() as conn:
        gt = conn.execute("SELECT ilk_tarih, son_tarih, toplam_para FROM kiyaslama_global_tarih WHERE user_id=?",
                          (user_id,)).fetchone()
    try:
        toplam_para_gt = gt["toplam_para"] if gt else 0
    except (IndexError, KeyError):
        toplam_para_gt = 0
    global_tarih = {"ilk": gt["ilk_tarih"] if gt else "", "son": gt["son_tarih"] if gt else bugun_str, "toplam_para": toplam_para_gt}
    # Her kalem için günlük getiri hesapla (son_tarih - 1 gün)
    gunluk = {}
    with get_db() as conn:
        for pid, kl in kalemler.items():
            p = next((x for x in portfoyler if x["id"] == pid), None)
            if not p:
                continue
            son_tarih_p = p["son_tarih"]
            # Son tarihten bir önceki iş günü fiyatını bul (max 7 gün geriye git)
            from datetime import date as _d2, timedelta as _td3
            try:
                son_dt = _d2.fromisoformat(son_tarih_p)
            except Exception:
                continue
            for k in kl:
                s = k["sembol"]
                if not k["son_fiyat"]:
                    continue
                # Son tarihten geriye doğru fiyat ara
                onceki_f = None
                for offset in range(1, 8):
                    onceki_tarih = str(son_dt - _td3(days=offset))
                    r = conn.execute(
                        "SELECT fiyat FROM fiyat_gecmisi WHERE sembol=? AND tarih=?",
                        (s, onceki_tarih)
                    ).fetchone()
                    if r and r["fiyat"]:
                        onceki_f = r["fiyat"]
                        break
                if onceki_f:
                    pct = (k["son_fiyat"] / onceki_f - 1) * 100
                    gunluk[k["id"]] = {"pct": pct, "dun": onceki_f}

    return render_template("kiyaslama.html",
        portfoyler=portfoyler, kalemler=kalemler, bugun=bugun_str,
        global_tarih=global_tarih, gunluk=gunluk)


@app.route("/kiyaslama/tarih-guncelle", methods=["POST"])
@login_required
def kiyaslama_tarih_guncelle():
    """Global tarihi kaydet ve tüm portföylerin fiyatlarını güncelle."""
    from price_fetcher import tefas_aralik_cek, fetch_hisse_toplu, fetch_hisse_fiyatlari
    user_id = session["user_id"]
    ilk_tarih = request.form["ilk_tarih"]
    son_tarih = request.form["son_tarih"]
    toplam_para_str = request.form.get("toplam_para", "").replace(".", "").replace(",", ".").strip()
    try:
        toplam_para = float(toplam_para_str) if toplam_para_str else None
    except:
        toplam_para = None
    # Boşsa mevcut değeri koru
    if toplam_para is None:
        with get_db() as _c:
            _gt = _c.execute("SELECT toplam_para FROM kiyaslama_global_tarih WHERE user_id=?", (user_id,)).fetchone()
            toplam_para = _gt["toplam_para"] if _gt else 0

    # Global tarihi ve toplam parayı kaydet
    with get_db() as conn:
        conn.execute("""
            INSERT INTO kiyaslama_global_tarih (user_id, ilk_tarih, son_tarih, toplam_para)
            VALUES (?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET ilk_tarih=excluded.ilk_tarih,
                son_tarih=excluded.son_tarih, toplam_para=excluded.toplam_para
        """, (user_id, ilk_tarih, son_tarih, toplam_para))
        # Tüm portföylerin tarihlerini ve toplam parasını güncelle
        conn.execute("""
            UPDATE kiyaslama_portfoy SET ilk_tarih=?, son_tarih=?, toplam_para=? WHERE user_id=?
        """, (ilk_tarih, son_tarih, toplam_para, user_id))
        portfoyler = conn.execute(
            "SELECT id FROM kiyaslama_portfoy WHERE user_id=?", (user_id,)
        ).fetchall()

    from datetime import date as _date
    ilk_date = _date.fromisoformat(ilk_tarih)
    son_date = _date.fromisoformat(son_tarih)

    def _guncelle_arka_plan():
        from price_fetcher import tefas_aralik_cek, fetch_hisse_toplu
        def _piyasa(sembol):
            with get_db() as c:
                r = c.execute("SELECT piyasa FROM semboller WHERE kod=? LIMIT 1", (sembol,)).fetchone()
                if r: return r["piyasa"]
                r2 = c.execute("SELECT tur FROM islemler WHERE sembol=? LIMIT 1", (sembol,)).fetchone()
                return r2["tur"] if r2 else "BIST"

        def _tam_fiyat(sembol, tarih):
            with get_db() as c:
                # Tam tarih eşleşmesi
                r = c.execute("SELECT fiyat FROM fiyat_gecmisi WHERE sembol=? AND tarih=?",
                              (sembol, tarih)).fetchone()
                if r: return r["fiyat"]
                # Bulunamazsa o tarihten sonraki en yakın fiyatı al (max 5 gün)
                from datetime import date as _d, timedelta as _td
                try:
                    dt = _d.fromisoformat(tarih)
                except Exception:
                    return None
                for offset in range(1, 6):
                    t2 = str(dt + _td(days=offset))
                    r2 = c.execute("SELECT fiyat FROM fiyat_gecmisi WHERE sembol=? AND tarih=?",
                                   (sembol, t2)).fetchone()
                    if r2: return r2["fiyat"]
            return None

        with get_db() as conn:
            portfoyler2 = conn.execute(
                "SELECT id FROM kiyaslama_portfoy WHERE user_id=?", (user_id,)
            ).fetchall()

        for p in portfoyler2:
            with get_db() as conn:
                kalemler = conn.execute(
                    "SELECT * FROM kiyaslama_kalem WHERE portfoy_id=?", (p["id"],)
                ).fetchall()

            fonlar = [k for k in kalemler if _piyasa(k["sembol"]) == "FON"]
            hisseler = [k for k in kalemler if _piyasa(k["sembol"]) != "FON"]

            for k in fonlar:
                s = k["sembol"]
                ilk_f = _tam_fiyat(s, ilk_tarih)
                son_f = _tam_fiyat(s, son_tarih)
                tarihler = set()
                if not ilk_f: tarihler.add(ilk_date)
                if not son_f: tarihler.add(son_date)
                if tarihler:
                    aralik = tefas_aralik_cek(s, min(tarihler), max(tarihler))
                    if not ilk_f and ilk_date in aralik:
                        ilk_f = aralik[ilk_date]
                        with get_db() as conn:
                            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                         (s, ilk_tarih, ilk_f))
                    if not son_f and son_date in aralik:
                        son_f = aralik[son_date]
                        with get_db() as conn:
                            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                         (s, son_tarih, son_f))
                if ilk_f:
                    with get_db() as conn:
                        conn.execute("UPDATE kiyaslama_kalem SET ilk_fiyat=? WHERE id=?", (ilk_f, k["id"]))
                if son_f:
                    with get_db() as conn:
                        conn.execute("UPDATE kiyaslama_kalem SET son_fiyat=? WHERE id=?", (son_f, k["id"]))

            if hisseler:
                tur_map = {k["sembol"]: _piyasa(k["sembol"]) for k in hisseler}
                prices = fetch_hisse_toplu([k["sembol"] for k in hisseler], tur_map=tur_map)
                for k in hisseler:
                    s = k["sembol"]
                    ilk_f = _tam_fiyat(s, ilk_tarih)
                    son_f = prices.get(s)
                    if son_f:
                        with get_db() as conn:
                            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                         (s, son_tarih, son_f))
                            conn.execute("UPDATE kiyaslama_kalem SET son_fiyat=? WHERE id=?", (son_f, k["id"]))
                    if ilk_f:
                        with get_db() as conn:
                            conn.execute("UPDATE kiyaslama_kalem SET ilk_fiyat=? WHERE id=?", (ilk_f, k["id"]))

    import threading
    t = threading.Thread(target=_guncelle_arka_plan, daemon=True)
    t.start()

    return redirect(url_for("kiyaslama", guncellendi=1))


@app.route("/kiyaslama/portfoy-ekle", methods=["POST"])
@login_required
def kiyaslama_portfoy_ekle():
    user_id = session["user_id"]
    with get_db() as conn:
        sayi = conn.execute(
            "SELECT COUNT(*) as c FROM kiyaslama_portfoy WHERE user_id=?", (user_id,)
        ).fetchone()["c"]
        if sayi >= 4:
            flash("En fazla 4 portföy oluşturabilirsiniz.", "error")
            return redirect(url_for("kiyaslama"))
        ad = request.form["ad"].strip()
        with get_db() as c2:
            gt = c2.execute("SELECT ilk_tarih, son_tarih, toplam_para FROM kiyaslama_global_tarih WHERE user_id=?",
                           (user_id,)).fetchone()
        ilk_tarih = gt["ilk_tarih"] if gt else ""
        son_tarih = gt["son_tarih"] if gt else ""
        toplam_para = gt["toplam_para"] if gt else 0
        conn.execute(
            "INSERT INTO kiyaslama_portfoy (user_id,ad,ilk_tarih,son_tarih,toplam_para,sira) VALUES (?,?,?,?,?,?)",
            (user_id, ad, ilk_tarih, son_tarih, toplam_para, sayi)
        )
    return redirect(url_for("kiyaslama"))


@app.route("/kiyaslama/portfoy-duzenle", methods=["POST"])
@login_required
def kiyaslama_portfoy_duzenle():
    from price_fetcher import fetch_fon_fiyatlari as _tefas, fetch_hisse_fiyatlari as _yahoo

    def _piyasa_bul(sembol):
        with get_db() as c:
            r = c.execute("SELECT piyasa FROM semboller WHERE kod=? LIMIT 1", (sembol,)).fetchone()
            if r: return r["piyasa"]
            r2 = c.execute("SELECT tur FROM islemler WHERE sembol=? LIMIT 1", (sembol,)).fetchone()
            return r2["tur"] if r2 else "BIST"

    def _fiyat_cek(sembol, tarih):
        f = get_fiyat(sembol, tarih)
        if f: return f
        piyasa = _piyasa_bul(sembol)
        if piyasa == "FON":
            prices, _ = _tefas([sembol])
            return prices.get(sembol)
        else:
            tur_map = {sembol: piyasa}
            prices, _, _ = _yahoo([sembol], tur_map=tur_map)
            gun_dict = prices.get(sembol, {})
            return gun_dict.get(tarih) or (list(gun_dict.values())[-1] if gun_dict else None)

    user_id = session["user_id"]
    pid = int(request.form["portfoy_id"])
    ad = request.form["ad"].strip()
    toplam_para = float(request.form["toplam_para"].replace(".", "").replace(",", "."))

    with get_db() as conn:
        conn.execute("""
            UPDATE kiyaslama_portfoy SET ad=?, toplam_para=?
            WHERE id=? AND user_id=?
        """, (ad, toplam_para, pid, user_id))
        # Fiyatları sıfırla — Güncelle butonu ile çekilecek
        conn.execute("UPDATE kiyaslama_kalem SET ilk_fiyat=NULL, son_fiyat=NULL WHERE portfoy_id=?", (pid,))

    flash("Portföy güncellendi. Fiyatları almak için Güncelle butonuna tıklayın.", "success")
    return redirect(url_for("kiyaslama"))


@app.route("/kiyaslama/portfoy-sil/<int:pid>")
@login_required
def kiyaslama_portfoy_sil(pid):
    user_id = session["user_id"]
    with get_db() as conn:
        conn.execute("DELETE FROM kiyaslama_kalem WHERE portfoy_id=?", (pid,))
        conn.execute("DELETE FROM kiyaslama_portfoy WHERE id=? AND user_id=?", (pid, user_id))
    return redirect(url_for("kiyaslama"))


@app.route("/kiyaslama/kalem-ekle", methods=["POST"])
@login_required
def kiyaslama_kalem_ekle():
    user_id = session["user_id"]
    portfoy_id = int(request.form["portfoy_id"])
    sembol = request.form["sembol"].strip().upper()
    agirlik = float(request.form["agirlik"].replace(",", "."))
    ilk_fiyat_str = request.form.get("ilk_fiyat", "").replace(",", ".").strip()
    son_fiyat_str = request.form.get("son_fiyat", "").replace(",", ".").strip()

    # Portföy tarihlerini al
    with get_db() as conn:
        p = conn.execute("SELECT * FROM kiyaslama_portfoy WHERE id=? AND user_id=?",
                         (portfoy_id, user_id)).fetchone()
        if not p:
            return redirect(url_for("kiyaslama"))
        kalem_sayi = conn.execute(
            "SELECT COUNT(*) as c FROM kiyaslama_kalem WHERE portfoy_id=?", (portfoy_id,)
        ).fetchone()["c"]
        if kalem_sayi >= 50:
            flash("Portföye en fazla 10 kalem eklenebilir.", "error")
            return redirect(url_for("kiyaslama"))

    from price_fetcher import fetch_fon_fiyatlari as _tefas, fetch_hisse_fiyatlari as _yahoo

    def _piyasa_bul(sembol):
        with get_db() as c:
            r = c.execute("SELECT piyasa FROM semboller WHERE kod=? LIMIT 1", (sembol,)).fetchone()
            if r: return r["piyasa"]
            r2 = c.execute("SELECT tur FROM islemler WHERE sembol=? LIMIT 1", (sembol,)).fetchone()
            return r2["tur"] if r2 else "BIST"

    def _fiyat_cek(sembol, tarih):
        """DB → TEFAS/Yahoo fallback ile fiyat çek."""
        f = get_fiyat(sembol, tarih)
        if f: return f
        piyasa = _piyasa_bul(sembol)
        if piyasa == "FON":
            prices, _ = _tefas([sembol])
            return prices.get(sembol)
        else:
            tur_map = {sembol: piyasa}
            prices, _, _ = _yahoo([sembol], tur_map=tur_map)
            gun_dict = prices.get(sembol, {})
            return gun_dict.get(tarih) or (list(gun_dict.values())[-1] if gun_dict else None)

    # İlk fiyat: DB'den dene, yoksa TEFAS/Yahoo'dan çek, yoksa manuel
    ilk_fiyat = None
    if not ilk_fiyat_str:
        ilk_fiyat = _fiyat_cek(sembol, p["ilk_tarih"])
    else:
        try:
            ilk_fiyat = float(ilk_fiyat_str)
        except:
            pass

    # Son fiyat: DB'den dene, yoksa TEFAS/Yahoo'dan çek, yoksa manuel
    bugun_str = str(bugun())
    son_fiyat = None
    if not son_fiyat_str:
        son_fiyat = _fiyat_cek(sembol, p["son_tarih"])
    if not son_fiyat and son_fiyat_str:
        try:
            son_fiyat = float(son_fiyat_str)
        except:
            pass

    vergi_str = request.form.get("vergi_orani", "0").replace(",", ".").strip()
    try:
        vergi_orani = float(vergi_str) if vergi_str else 0
    except:
        vergi_orani = 0
    with get_db() as conn:
        max_sira = conn.execute(
            "SELECT COALESCE(MAX(sira),-1) as m FROM kiyaslama_kalem WHERE portfoy_id=?", (portfoy_id,)
        ).fetchone()["m"]
        conn.execute(
            "INSERT INTO kiyaslama_kalem (portfoy_id,sembol,agirlik,ilk_fiyat,son_fiyat,vergi_orani,sira) VALUES (?,?,?,?,?,?,?)",
            (portfoy_id, sembol, agirlik, ilk_fiyat, son_fiyat, vergi_orani, max_sira + 1)
        )
    return redirect(url_for("kiyaslama"))


@app.route("/kiyaslama/kalem-duzenle", methods=["POST"])
@login_required
def kiyaslama_kalem_duzenle():
    user_id = session["user_id"]
    kid = int(request.form["kalem_id"])
    sembol = request.form["sembol"].strip().upper()
    agirlik = float(request.form["agirlik"].replace(",", "."))
    ilk_fiyat_str = request.form.get("ilk_fiyat", "").replace(",", ".").strip()
    son_fiyat_str = request.form.get("son_fiyat", "").replace(",", ".").strip()
    vergi_str = request.form.get("vergi_orani", "0").replace(",", ".").strip()
    try:
        ilk_fiyat = float(ilk_fiyat_str) if ilk_fiyat_str else None
    except:
        ilk_fiyat = None
    try:
        son_fiyat = float(son_fiyat_str) if son_fiyat_str else None
    except:
        son_fiyat = None
    try:
        vergi_orani = float(vergi_str) if vergi_str else 0
    except:
        vergi_orani = 0
    with get_db() as conn:
        k = conn.execute("SELECT portfoy_id FROM kiyaslama_kalem WHERE id=?", (kid,)).fetchone()
        if k:
            p = conn.execute("SELECT user_id FROM kiyaslama_portfoy WHERE id=?", (k["portfoy_id"],)).fetchone()
            if p and p["user_id"] == user_id:
                conn.execute("""
                    UPDATE kiyaslama_kalem SET sembol=?, agirlik=?, ilk_fiyat=?, son_fiyat=?, vergi_orani=?
                    WHERE id=?
                """, (sembol, agirlik, ilk_fiyat, son_fiyat, vergi_orani, kid))
    return redirect(url_for("kiyaslama"))


@app.route("/kiyaslama/kalem-sil/<int:kid>")
@login_required
def kiyaslama_kalem_sil(kid):
    user_id = session["user_id"]
    with get_db() as conn:
        k = conn.execute("SELECT portfoy_id FROM kiyaslama_kalem WHERE id=?", (kid,)).fetchone()
        if k:
            p = conn.execute("SELECT user_id FROM kiyaslama_portfoy WHERE id=?",
                             (k["portfoy_id"],)).fetchone()
            if p and p["user_id"] == user_id:
                conn.execute("DELETE FROM kiyaslama_kalem WHERE id=?", (kid,))
    return redirect(url_for("kiyaslama"))


@app.route("/kiyaslama/fiyat-guncelle/<int:pid>")
@login_required
def kiyaslama_fiyat_guncelle(pid):
    """İlk ve son fiyatları toplu çek."""
    from price_fetcher import fetch_fon_fiyatlari, fetch_hisse_fiyatlari, fetch_hisse_toplu
    user_id = session["user_id"]
    bugun_str = str(bugun())
    with get_db() as conn:
        p = conn.execute("SELECT * FROM kiyaslama_portfoy WHERE id=? AND user_id=?",
                         (pid, user_id)).fetchone()
        if not p:
            return redirect(url_for("kiyaslama"))
        kalemler = conn.execute(
            "SELECT * FROM kiyaslama_kalem WHERE portfoy_id=?", (pid,)
        ).fetchall()

    ilk_tarih = p["ilk_tarih"]
    son_tarih = p["son_tarih"]

    from price_fetcher import tefas_aralik_cek, fetch_hisse_toplu, fetch_hisse_fiyatlari
    from datetime import date as _date
    ilk_date = _date.fromisoformat(ilk_tarih)
    son_date = _date.fromisoformat(son_tarih)
    bugun_date = _date.fromisoformat(bugun_str)

    # Piyasa bilgisini belirle
    def _piyasa(sembol):
        with get_db() as c:
            r = c.execute("SELECT piyasa FROM semboller WHERE kod=? LIMIT 1", (sembol,)).fetchone()
            if r: return r["piyasa"]
            r2 = c.execute("SELECT tur FROM islemler WHERE sembol=? LIMIT 1", (sembol,)).fetchone()
            return r2["tur"] if r2 else "BIST"

    piyasa_map = {k["sembol"]: _piyasa(k["sembol"]) for k in kalemler}
    fonlar = [k for k in kalemler if piyasa_map[k["sembol"]] == "FON"]
    hisseler = [k for k in kalemler if piyasa_map[k["sembol"]] != "FON"]

    # Tüm kalemleri güncelle
    for k in kalemler:
        s = k["sembol"]
        pm = piyasa_map[s]

        def _tam_fiyat(sembol, tarih):
            """Tam tarih eşleşmesi — <= değil."""
            with get_db() as c:
                r = c.execute("SELECT fiyat FROM fiyat_gecmisi WHERE sembol=? AND tarih=?",
                              (sembol, tarih)).fetchone()
                return r["fiyat"] if r else None

        ilk_f = _tam_fiyat(s, ilk_tarih)
        son_f = _tam_fiyat(s, son_tarih)

        if pm == "FON":
            # TEFAS'tan belirli tarih aralığı için çek
            tarihler = set()
            if not ilk_f: tarihler.add(ilk_date)
            if not son_f: tarihler.add(son_date)
            if tarihler:
                bas = min(tarihler)
                bit = max(tarihler)
                aralik = tefas_aralik_cek(s, bas, bit)
                if not ilk_f and ilk_date in aralik:
                    ilk_f = aralik[ilk_date]
                    with get_db() as conn:
                        conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                     (s, ilk_tarih, ilk_f))
                if not son_f:
                    # Sadece tam tarih eşleşmesinde yaz, farklı tarihin fiyatını uydurma
                    if son_date in aralik:
                        son_f = aralik[son_date]
                        with get_db() as conn:
                            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                         (s, son_tarih, son_f))
        else:
            # Hisse: toplu Yahoo
            if not son_f:
                tur_map = {s: pm}
                prices = fetch_hisse_toplu([s], tur_map=tur_map)
                son_f = prices.get(s)
                if son_f:
                    with get_db() as conn:
                        conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                     (s, son_tarih, son_f))

        if ilk_f:
            with get_db() as conn:
                conn.execute("UPDATE kiyaslama_kalem SET ilk_fiyat=? WHERE id=?", (ilk_f, k["id"]))
        if son_f:
            with get_db() as conn:
                conn.execute("UPDATE kiyaslama_kalem SET son_fiyat=? WHERE id=?", (son_f, k["id"]))




    flash("Son fiyatlar güncellendi.", "success")
    return redirect(url_for("kiyaslama"))


@app.route("/api/son-fiyat")
@login_required
def api_son_fiyat():
    sembol = request.args.get("sembol","").strip().upper()
    tur = request.args.get("tur","")
    if not sembol:
        return jsonify({})

    # 1) DB'de var mı? (sadece FON için cache kullan)
    if tur == "FON" or not tur:
        with get_db() as conn:
            row = conn.execute(
                "SELECT fiyat, tarih FROM fiyat_gecmisi WHERE sembol=? ORDER BY tarih DESC LIMIT 1",
                (sembol,)).fetchone()
        if row:
            return jsonify({"fiyat": row["fiyat"], "tarih": row["tarih"], "kaynak": "db"})

    # Eğer tur gelmemişse DB'den bul
    if not tur:
        with get_db() as conn:
            s = conn.execute("SELECT piyasa FROM semboller WHERE kod=? LIMIT 1", (sembol,)).fetchone()
            if s:
                tur = s["piyasa"]  # FON, BIST, ABD
    if tur == "FON":
        try:
            from price_fetcher import fetch_tefas_fon, son_is_gunu
            fiyat = fetch_tefas_fon(sembol, son_is_gunu())
            if fiyat:
                tarih = str(bugun())
                with get_db() as conn:
                    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                 (sembol, tarih, fiyat))
                return jsonify({"fiyat": round(fiyat,6), "tarih": tarih, "kaynak": "TEFAS"})
        except Exception as e:
            return jsonify({"hata": f"TEFAS: {str(e)[:60]}", "tur": tur})

    # 3a) BIST → önce TradingView (anlık)
    if tur == "BIST":
        from price_fetcher import fetch_bist_tradingview
        _bv = fetch_bist_tradingview([sembol]).get(sembol)
        if _bv:
            return jsonify({"fiyat": _bv, "tarih": str(bugun()), "kaynak": "TradingView"})

    # 3) BIST ve ABD → Yahoo Finance (direkt requests)
    if tur in ("BIST", "ABD"):
        import requests as req
        yahoo_sembol = f"{sembol}.IS" if tur == "BIST" else sembol
        try:
            r = req.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sembol}"
                f"?interval=1d&range=5d",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json",
                },
                timeout=10
            )
            if r.status_code == 200:
                data = r.json()
                meta = data["chart"]["result"][0]["meta"]
                closes = data["chart"]["result"][0]["indicators"]["quote"][0]["close"]
                timestamps = data["chart"]["result"][0]["timestamp"]
                fiyat = None
                tarih = None
                saat = None
                # regularMarketTime = son işlem saati
                market_time = meta.get("regularMarketTime")
                if market_time:
                    from datetime import datetime as dt
                    saat = dt.fromtimestamp(market_time, tz=ZoneInfo("Europe/Istanbul")).strftime("%H:%M")
                for i in range(len(closes)-1, -1, -1):
                    if closes[i] is not None:
                        fiyat = round(float(closes[i]), 4)
                        from datetime import datetime as dt
                        tarih = str(dt.fromtimestamp(timestamps[i]).date())
                        break
                if fiyat:
                    with get_db() as conn:
                        conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                                     (sembol, tarih, fiyat))
                    return jsonify({"fiyat": fiyat, "tarih": tarih, "saat": saat, "kaynak": "Yahoo"})
        except Exception as e:
            return jsonify({"hata": f"Yahoo: {str(e)[:60]}", "tur": tur})

    return jsonify({"hata": f"{sembol} fiyatı alınamadı — manuel gir", "tur": tur})

@app.route("/api/sembol-ara")
@login_required
def sembol_ara():
    q = request.args.get("q","").strip().upper()
    piyasa = request.args.get("piyasa","")
    if len(q) < 1:
        return jsonify([])

    with get_db() as conn:
        if piyasa:
            rows = conn.execute("""
                SELECT kod, ad, piyasa FROM semboller
                WHERE (kod LIKE ? OR ad LIKE ?) AND piyasa=?
                ORDER BY kod LIMIT 20
            """, (f"{q}%", f"%{q}%", piyasa)).fetchall()
        else:
            rows = conn.execute("""
                SELECT kod, ad, piyasa FROM semboller
                WHERE kod LIKE ? OR ad LIKE ?
                ORDER BY kod LIMIT 20
            """, (f"{q}%", f"%{q}%")).fetchall()

        sonuclar = [{"kod": r["kod"], "ad": r["ad"] or "", "piyasa": r["piyasa"]} for r in rows]

        if not sonuclar:
            mevcut = conn.execute("""
                SELECT DISTINCT sembol, tur FROM islemler
                WHERE user_id=? AND sembol LIKE ?
                ORDER BY sembol LIMIT 10
            """, (session["user_id"], f"{q}%")).fetchall()
            sonuclar = [{"kod": r["sembol"], "ad": "", "piyasa": r["tur"]} for r in mevcut]

    return jsonify(sonuclar)

@app.route("/admin/sembol-guncelle", methods=["GET","POST"])
@login_required
def sembol_guncelle():
    """Sembol listelerini güncelle — admin only."""
    import threading
    from sembol_cek import sembolleri_guncelle, init_sembol_tablosu

    init_sembol_tablosu(DB_PATH)

    def _guncelle():
        with app.app_context():
            n = sembolleri_guncelle(DB_PATH)
            simdi = datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S")
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO price_fetch_log (tarih,sonuc,detay) VALUES (?,?,?)",
                    (simdi, "Sembol-Güncelle", f"{n} sembol güncellendi"))

    t = threading.Thread(target=_guncelle, daemon=True)
    t.start()
    flash("⏳ Sembol listesi arka planda güncelleniyor (1-2 dakika).", "success")
    return redirect(url_for("ayarlar"))


# ══════════════════════════════════════════════════════════════════════════
# AI Asistan — Claude tool-use ile doğal dilde işlem yapma
# ══════════════════════════════════════════════════════════════════════════
# Silme/geri alınamaz işlemler için önce kullanıcı onayı istenir; bu isimler
# ASISTAN_TOOLS'daki tool isimleriyle birebir eşleşmeli.
ASISTAN_YIKICI_ARACLAR = {"islem_sil", "hesap_sil", "arac_sil"}

ASISTAN_TOOLS = [
    {
        "name": "portfoy_ozeti",
        "description": "Kullanıcının portföy özetini getirir: Yatırım Fonları / Borsa TR / Borsa ABD toplam değeri, ana para, kar/zarar ve nakit bakiyeleri (TL üzerinden). Belirli bir hesaba göre filtrelenebilir.",
        "input_schema": {
            "type": "object",
            "properties": {
                "hesap": {"type": "string", "description": "Sadece bu hesaba göre hesapla (örn. 'Ana Hesap'). Verilmezse tüm hesaplar birlikte."}
            },
        },
    },
    {
        "name": "islem_listele",
        "description": "Kullanıcının alım/satım işlem geçmişini listeler; sembol, tür, hesap veya tarih aralığına göre filtrelenebilir. Sonuçlar en yeniden en eskiye sıralıdır.",
        "input_schema": {
            "type": "object",
            "properties": {
                "sembol": {"type": "string", "description": "Örn. 'TLY', 'THYAO'"},
                "tur": {"type": "string", "enum": ["FON", "ABD"]},
                "hesap": {"type": "string"},
                "tarih_bas": {"type": "string", "description": "YYYY-MM-DD"},
                "tarih_bit": {"type": "string", "description": "YYYY-MM-DD"},
                "limit": {"type": "integer", "description": "Kaç kayıt dönsün, varsayılan 20"},
            },
        },
    },
    {
        "name": "fiyat_getir",
        "description": "Bir sembolün bilinen en güncel fiyatını (fiyat geçmişi tablosundan) getirir.",
        "input_schema": {
            "type": "object",
            "properties": {"sembol": {"type": "string"}},
            "required": ["sembol"],
        },
    },
    {
        "name": "nakit_bakiye_getir",
        "description": "Kullanıcının USD ve TRY nakit bakiyelerini getirir.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "islem_ekle",
        "description": "Yeni bir alım veya satım işlemi ekler (fon ya da hisse senedi). Geri alınabilir — istenirse sonradan silinebilir, bu yüzden onay gerektirmez.",
        "input_schema": {
            "type": "object",
            "properties": {
                "sembol": {"type": "string"},
                "tur": {"type": "string", "enum": ["FON", "BIST", "ABD"], "description": "FON=yatırım fonu, BIST=Türk hissesi, ABD=Amerikan hissesi"},
                "alissat": {"type": "string", "enum": ["Alış", "Satış"]},
                "adet": {"type": "number"},
                "fiyat": {"type": "number", "description": "Birim fiyat (adet başına)"},
                "tarih": {"type": "string", "description": "YYYY-MM-DD, verilmezse bugün"},
                "hesap": {"type": "string", "description": "Kullanıcının hesaplarından biri, verilmezse boş bırakılır"},
                "araci_kurum": {"type": "string"},
            },
            "required": ["sembol", "tur", "alissat", "adet", "fiyat"],
        },
    },
    {
        "name": "islem_duzenle",
        "description": "Var olan bir işlemi düzenler. Sadece değiştirilecek alanları gönder, gönderilmeyenler olduğu gibi kalır.",
        "input_schema": {
            "type": "object",
            "properties": {
                "islem_id": {"type": "integer"},
                "sembol": {"type": "string"},
                "tur": {"type": "string", "enum": ["FON", "ABD"]},
                "alissat": {"type": "string", "enum": ["Alış", "Satış"]},
                "adet": {"type": "number"},
                "fiyat": {"type": "number"},
                "tarih": {"type": "string", "description": "YYYY-MM-DD"},
                "hesap": {"type": "string"},
                "araci_kurum": {"type": "string"},
            },
            "required": ["islem_id"],
        },
    },
    {
        "name": "islem_sil",
        "description": "Bir işlemi kalıcı olarak siler. GERİ ALINAMAZ — mutlaka önce kullanıcıya hangi işlemin silineceğini açıkla ve onay bekle.",
        "input_schema": {
            "type": "object",
            "properties": {"islem_id": {"type": "integer"}},
            "required": ["islem_id"],
        },
    },
    {
        "name": "fiyat_gir",
        "description": "Bir sembol için belirli bir tarihte manuel fiyat girer/günceller.",
        "input_schema": {
            "type": "object",
            "properties": {
                "sembol": {"type": "string"},
                "fiyat": {"type": "number"},
                "tarih": {"type": "string", "description": "YYYY-MM-DD, verilmezse bugün"},
            },
            "required": ["sembol", "fiyat"],
        },
    },
    {
        "name": "nakit_guncelle",
        "description": "USD veya TRY nakit bakiyesini bir aracı kurumda yeni bir değere ayarlar (mevcut değerin üzerine yazar).",
        "input_schema": {
            "type": "object",
            "properties": {
                "para_birimi": {"type": "string", "enum": ["USD", "TRY"]},
                "araci_kurum": {"type": "string", "description": "Aracı kurum adı, verilmezse Midas"},
                "tutar": {"type": "number"},
            },
            "required": ["para_birimi", "tutar"],
        },
    },
    {
        "name": "hesap_ekle",
        "description": "Yeni bir portföy hesabı ekler (örn. 'Ana Hesap', 'Emeklilik').",
        "input_schema": {
            "type": "object",
            "properties": {"ad": {"type": "string"}},
            "required": ["ad"],
        },
    },
    {
        "name": "hesap_sil",
        "description": "Bir hesabı siler. GERİ ALINAMAZ — önce onay bekle.",
        "input_schema": {
            "type": "object",
            "properties": {"ad": {"type": "string"}},
            "required": ["ad"],
        },
    },
    {
        "name": "arac_ekle",
        "description": "Yeni bir aracı kurum ekler.",
        "input_schema": {
            "type": "object",
            "properties": {"ad": {"type": "string"}},
            "required": ["ad"],
        },
    },
    {
        "name": "arac_sil",
        "description": "Bir aracı kurumu siler. GERİ ALINAMAZ — önce onay bekle.",
        "input_schema": {
            "type": "object",
            "properties": {"ad": {"type": "string"}},
            "required": ["ad"],
        },
    },
]


def asistan_sistem_prompt(user_id):
    with get_db() as conn:
        hesaplar = [r["ad"] for r in conn.execute("SELECT ad FROM hesaplar WHERE user_id=?", (user_id,)).fetchall()]
        aracilar = [r["ad"] for r in conn.execute("SELECT ad FROM aracilar WHERE user_id=?", (user_id,)).fetchall()]
        semboller = conn.execute(
            "SELECT DISTINCT sembol, tur FROM islemler WHERE user_id=? ORDER BY tur, sembol", (user_id,)
        ).fetchall()
    sembol_ozet = ", ".join(f"{r['sembol']} ({r['tur']})" for r in semboller) or "henüz işlem yok"
    return f"""Sen Yatırım Takip uygulamasının içine gömülü bir asistansın. Kullanıcının portföyüyle ilgili
sorularını cevaplar ve verdiğin araçlarla onun adına işlem yaparsın (işlem ekleme/düzenleme/silme,
fiyat girme, nakit güncelleme, hesap/aracı kurum yönetimi).

Bugünün tarihi: {bugun().isoformat()} (Europe/Istanbul).
Kullanıcının hesapları: {", ".join(hesaplar) or "yok"}.
Kullanıcının aracı kurumları: {", ".join(aracilar) or "yok"}.
Kullanıcının işlem geçmişindeki semboller: {sembol_ozet}.

Kurallar:
- Kısa, net ve samimi Türkçe konuş. Gereksiz uzatma.
- Rakamları kullanıcının yazdığı gibi yorumla (virgül ondalık ayracı olabilir), TL/USD para birimini net anla.
- Tarih belirtilmezse bugünü kullan. Tarihleri YYYY-MM-DD formatında araçlara gönder.
- "tur" alanı için FON=yatırım fonu, BIST=Türk hissesi/BİST, ABD=Amerikan hissesi.
- Bir istek belirsizse (örn. hangi hesap, hangi işlem) önce kısaca sor, tahmin etme.
- islem_sil, hesap_sil, arac_sil GERİ ALINAMAZ işlemlerdir — bunları çağırmadan önce ne yapacağını
  kullanıcıya özetle; sistem zaten ayrıca bir onay adımı gösterecek, sen sadece net bir açıklama yap.
- Bir seferde genelde tek bir araç çağır; birden fazla adım gerekiyorsa sırayla ilerle.
- İşlem yaptıktan sonra kullanıcıya ne yaptığını kısaca özetle (sembol, adet, tutar gibi)."""


def asistan_aciklama(tool_adi, girdi, user_id):
    """Yıkıcı bir araç çağrısı için kullanıcıya gösterilecek insan-okunur açıklama üretir."""
    try:
        if tool_adi == "islem_sil":
            with get_db() as conn:
                row = conn.execute(
                    "SELECT * FROM islemler WHERE id=? AND user_id=?", (girdi.get("islem_id"), user_id)
                ).fetchone()
            if row:
                return (f"{row['sembol']} sembolündeki {row['tarih']} tarihli, {row['adet']} adet "
                        f"{row['alissat']} işlemi ({row['tutar']} {row['para_birimi'] or 'TRY'}) kalıcı olarak silinecek.")
            return f"#{girdi.get('islem_id')} numaralı işlem silinecek."
        if tool_adi == "hesap_sil":
            return f"'{girdi.get('ad')}' adlı hesap silinecek."
        if tool_adi == "arac_sil":
            return f"'{girdi.get('ad')}' adlı aracı kurum silinecek."
    except Exception:
        pass
    return f"{tool_adi} işlemi ({json.dumps(girdi, ensure_ascii=False)}) uygulanacak."


def execute_asistan_tool(tool_adi, girdi, user_id):
    """Bir asistan aracını gerçekten çalıştırır. Tüm sorgular user_id ile sınırlıdır."""
    if tool_adi == "portfoy_ozeti":
        hesap_filtre = girdi.get("hesap") or "Hepsi"
        portfoy = hesapla_portfoy(user_id, hesap_filtre)
        usd_try = get_usd_try()

        def s(lst, k):
            return sum(p[k] for p in lst if p.get(k) is not None)

        fon = [p for p in portfoy if p["tur"] == "FON"]
        bist = [p for p in portfoy if p["tur"] == "BIST"]
        abd = [p for p in portfoy if p["tur"] == "ABD"]
        fon_deger = s(fon, "mevcut_deger")
        bist_deger = s(bist, "mevcut_deger")
        abd_deger_usd = s(abd, "mevcut_deger")
        abd_deger_tl = abd_deger_usd * usd_try if usd_try else 0
        fon_ana = toplam_net_yatirim(user_id, "FON", hesap_filtre)
        bist_ana = toplam_net_yatirim(user_id, "BIST", hesap_filtre)
        abd_ana_usd = toplam_net_yatirim(user_id, "ABD", hesap_filtre)
        with get_db() as conn:
            nakit_rows = conn.execute(
                "SELECT para_birimi, SUM(tutar) AS tutar FROM nakit_bakiye WHERE user_id=? GROUP BY para_birimi", (user_id,)
            ).fetchall()
        nakit = {r["para_birimi"]: r["tutar"] for r in nakit_rows}
        nakit_usd_tl = nakit.get("USD", 0) * usd_try if usd_try else 0
        genel_toplam = fon_deger + bist_deger + abd_deger_tl + nakit.get("TRY", 0) + nakit_usd_tl
        return {
            "hesap_filtre": hesap_filtre,
            "usd_try_kuru": usd_try,
            "fon": {
                "deger_tl": round(fon_deger, 2), "ana_para_tl": round(fon_ana, 2),
                "kar_tl": round(fon_deger - fon_ana, 2),
                "pozisyonlar": [{"sembol": p["sembol"], "adet": round(p["kalan_adet"], 4),
                                  "mevcut_deger_tl": round(p["mevcut_deger"], 2)} for p in fon],
            },
            "bist": {"deger_tl": round(bist_deger, 2), "ana_para_tl": round(bist_ana, 2),
                     "kar_tl": round(bist_deger - bist_ana, 2)},
            "abd": {"deger_usd": round(abd_deger_usd, 2), "deger_tl": round(abd_deger_tl, 2),
                    "ana_para_usd": round(abd_ana_usd, 2), "kar_usd": round(abd_deger_usd - abd_ana_usd, 2)},
            "nakit": {"USD": nakit.get("USD", 0), "TRY": nakit.get("TRY", 0)},
            "genel_toplam_tl": round(genel_toplam, 2),
        }

    if tool_adi == "islem_listele":
        conditions = ["user_id=?"]
        params = [user_id]
        if girdi.get("sembol"):
            conditions.append("sembol=?")
            params.append(girdi["sembol"].strip().upper())
        if girdi.get("tur"):
            conditions.append("tur=?")
            params.append(girdi["tur"])
        if girdi.get("hesap"):
            conditions.append("hesap=?")
            params.append(girdi["hesap"])
        if girdi.get("tarih_bas"):
            conditions.append("tarih>=?")
            params.append(girdi["tarih_bas"])
        if girdi.get("tarih_bit"):
            conditions.append("tarih<=?")
            params.append(girdi["tarih_bit"])
        limit = int(girdi.get("limit") or 20)
        where = " AND ".join(conditions)
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT * FROM islemler WHERE {where} ORDER BY tarih DESC LIMIT ?", params + [limit]
            ).fetchall()
        return {"islemler": [dict(r) for r in rows]}

    if tool_adi == "fiyat_getir":
        sembol = girdi["sembol"].strip().upper()
        fiyat = get_son_fiyat(sembol)
        if fiyat is None:
            return {"bulunamadi": True, "sembol": sembol}
        return {"sembol": sembol, "fiyat": fiyat}

    if tool_adi == "nakit_bakiye_getir":
        with get_db() as conn:
            rows = conn.execute(
                "SELECT para_birimi, SUM(tutar) AS tutar FROM nakit_bakiye WHERE user_id=? GROUP BY para_birimi", (user_id,)
            ).fetchall()
        return {r["para_birimi"]: r["tutar"] for r in rows} or {"USD": 0, "TRY": 0}

    if tool_adi == "islem_ekle":
        sembol = girdi["sembol"].strip().upper()
        tur = girdi["tur"]
        alissat = girdi["alissat"]
        adet = float(girdi["adet"])
        fiyat = float(girdi["fiyat"])
        tarih = girdi.get("tarih") or bugun().isoformat()
        hesap = girdi.get("hesap") or ""
        araci_kurum = girdi.get("araci_kurum") or ""
        komisyon = _komisyon_hesapla(tur)
        tutar = _islem_tutari(adet, fiyat, alissat, komisyon)
        with get_db() as conn:
            cur = conn.execute("""
                INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (user_id, sembol, tur, hesap, araci_kurum, alissat, adet, fiyat, tutar, tarih, komisyon))
            islem_id = cur.lastrowid
            conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                         (sembol, tarih, fiyat))
        return {"eklendi": True, "islem_id": islem_id, "sembol": sembol, "tur": tur,
                "alissat": alissat, "adet": adet, "fiyat": fiyat, "tutar": tutar, "tarih": tarih}

    if tool_adi == "islem_duzenle":
        islem_id = girdi["islem_id"]
        with get_db() as conn:
            mevcut = conn.execute(
                "SELECT * FROM islemler WHERE id=? AND user_id=?", (islem_id, user_id)
            ).fetchone()
        if not mevcut:
            return {"hata": f"#{islem_id} numaralı işlem bulunamadı."}
        sembol = (girdi.get("sembol") or mevcut["sembol"]).strip().upper()
        tur = girdi.get("tur") or mevcut["tur"]
        alissat = girdi.get("alissat") or mevcut["alissat"]
        adet = float(girdi["adet"]) if girdi.get("adet") is not None else mevcut["adet"]
        fiyat = float(girdi["fiyat"]) if girdi.get("fiyat") is not None else mevcut["fiyat"]
        tarih = girdi.get("tarih") or mevcut["tarih"]
        hesap = girdi.get("hesap") if girdi.get("hesap") is not None else mevcut["hesap"]
        araci_kurum = girdi.get("araci_kurum") if girdi.get("araci_kurum") is not None else mevcut["araciKurum"]
        tutar = adet * fiyat
        with get_db() as conn:
            conn.execute("""
                UPDATE islemler SET sembol=?,tur=?,hesap=?,araciKurum=?,alissat=?,
                adet=?,fiyat=?,tutar=?,tarih=? WHERE id=? AND user_id=?
            """, (sembol, tur, hesap, araci_kurum, alissat, adet, fiyat, tutar, tarih, islem_id, user_id))
            conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol,tarih,fiyat) VALUES (?,?,?)",
                         (sembol, tarih, fiyat))
        return {"guncellendi": True, "islem_id": islem_id, "sembol": sembol, "alissat": alissat,
                "adet": adet, "fiyat": fiyat, "tutar": tutar, "tarih": tarih}

    if tool_adi == "islem_sil":
        islem_id = girdi["islem_id"]
        with get_db() as conn:
            row = conn.execute("SELECT * FROM islemler WHERE id=? AND user_id=?", (islem_id, user_id)).fetchone()
            if not row:
                return {"hata": f"#{islem_id} numaralı işlem bulunamadı."}
            conn.execute("DELETE FROM islemler WHERE id=? AND user_id=?", (islem_id, user_id))
        return {"silindi": True, "islem_id": islem_id, "sembol": row["sembol"]}

    if tool_adi == "fiyat_gir":
        sembol = girdi["sembol"].strip().upper()
        fiyat = float(girdi["fiyat"])
        tarih = girdi.get("tarih") or bugun().isoformat()
        with get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                         (sembol, tarih, fiyat))
        return {"guncellendi": True, "sembol": sembol, "fiyat": fiyat, "tarih": tarih}

    if tool_adi == "nakit_guncelle":
        pb = girdi["para_birimi"]
        tutar = float(girdi["tutar"])
        araci = (girdi.get("araci_kurum") or "Midas").strip()
        with get_db() as conn:
            conn.execute("""
                INSERT INTO nakit_bakiye (user_id, para_birimi, araciKurum, tutar) VALUES (?,?,?,?)
                ON CONFLICT(user_id, para_birimi, araciKurum) DO UPDATE SET tutar=excluded.tutar
            """, (user_id, pb, araci, tutar))
        return {"guncellendi": True, "para_birimi": pb, "araci_kurum": araci, "tutar": tutar}

    if tool_adi == "hesap_ekle":
        ad = girdi["ad"].strip()
        with get_db() as conn:
            conn.execute("INSERT INTO hesaplar (user_id,ad) VALUES (?,?)", (user_id, ad))
        return {"eklendi": True, "ad": ad}

    if tool_adi == "hesap_sil":
        ad = girdi["ad"].strip()
        with get_db() as conn:
            conn.execute("DELETE FROM hesaplar WHERE ad=? AND user_id=?", (ad, user_id))
        return {"silindi": True, "ad": ad}

    if tool_adi == "arac_ekle":
        ad = girdi["ad"].strip()
        with get_db() as conn:
            conn.execute("INSERT INTO aracilar (user_id,ad) VALUES (?,?)", (user_id, ad))
        return {"eklendi": True, "ad": ad}

    if tool_adi == "arac_sil":
        ad = girdi["ad"].strip()
        with get_db() as conn:
            conn.execute("DELETE FROM aracilar WHERE ad=? AND user_id=?", (ad, user_id))
        return {"silindi": True, "ad": ad}

    return {"hata": f"Bilinmeyen araç: {tool_adi}"}


def _content_bloklari(mesaj):
    """Anthropic SDK response.content bloklarını JSON'a yazılabilir sözlüklere çevirir."""
    return [b.model_dump() for b in mesaj]


def asistan_dongu(messages, user_id, adim=0):
    if adim >= 6:
        return {"tip": "cevap", "mesaj": "Bu istek için çok fazla adım gerekti, biraz daha basit ifade eder misin?", "gecmis": messages}

    yanit = asistan_client.messages.create(
        model=ASISTAN_MODEL, max_tokens=1500,
        system=asistan_sistem_prompt(user_id),
        messages=messages, tools=ASISTAN_TOOLS,
    )

    if yanit.stop_reason != "tool_use":
        metin = "".join(b.text for b in yanit.content if b.type == "text")
        messages.append({"role": "assistant", "content": _content_bloklari(yanit.content)})
        return {"tip": "cevap", "mesaj": metin, "gecmis": messages}

    asistan_mesaji = {"role": "assistant", "content": _content_bloklari(yanit.content)}
    tool_bloklari = [b for b in yanit.content if b.type == "tool_use"]
    normal = [b for b in tool_bloklari if b.name not in ASISTAN_YIKICI_ARACLAR]
    yikici = [b for b in tool_bloklari if b.name in ASISTAN_YIKICI_ARACLAR]

    hazir_sonuclar = {}
    for b in normal:
        try:
            hazir_sonuclar[b.id] = execute_asistan_tool(b.name, b.input, user_id)
        except Exception as e:
            hazir_sonuclar[b.id] = {"hata": str(e)}

    if yikici:
        messages.append(asistan_mesaji)
        onay_bekleyen = [{
            "tool_use_id": b.id, "name": b.name, "input": b.input,
            "aciklama": asistan_aciklama(b.name, b.input, user_id),
        } for b in yikici]
        return {"tip": "onay_gerekli", "onay_bekleyen": onay_bekleyen,
                "hazir_sonuclar": hazir_sonuclar, "gecmis": messages}

    tool_result_content = [
        {"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(hazir_sonuclar[b.id], ensure_ascii=False)}
        for b in tool_bloklari
    ]
    messages.append(asistan_mesaji)
    messages.append({"role": "user", "content": tool_result_content})
    return asistan_dongu(messages, user_id, adim + 1)


def asistan_dongu_devam(messages, user_id, hazir_sonuclar, onay_bekleyen, onaylandi, adim=0):
    tool_result_content = [
        {"type": "tool_result", "tool_use_id": tid, "content": json.dumps(sonuc, ensure_ascii=False)}
        for tid, sonuc in hazir_sonuclar.items()
    ]
    for ob in onay_bekleyen:
        if onaylandi:
            try:
                sonuc = execute_asistan_tool(ob["name"], ob["input"], user_id)
            except Exception as e:
                sonuc = {"hata": str(e)}
        else:
            sonuc = {"iptal_edildi": True, "mesaj": "Kullanıcı bu işlemi onaylamadı."}
        tool_result_content.append({
            "type": "tool_result", "tool_use_id": ob["tool_use_id"],
            "content": json.dumps(sonuc, ensure_ascii=False),
        })
    messages.append({"role": "user", "content": tool_result_content})
    return asistan_dongu(messages, user_id, adim)


@app.route("/api/asistan", methods=["POST"])
@login_required
def api_asistan():
    if not asistan_client:
        return jsonify({"tip": "hata", "mesaj": "Asistan için ANTHROPIC_API_KEY tanımlı değil."}), 500
    data = request.get_json(force=True) or {}
    mesaj = (data.get("mesaj") or "").strip()
    gecmis = data.get("gecmis") or []
    if not mesaj:
        return jsonify({"tip": "hata", "mesaj": "Boş mesaj."}), 400
    gecmis.append({"role": "user", "content": mesaj})
    try:
        sonuc = asistan_dongu(gecmis, session["user_id"])
    except Exception as e:
        return jsonify({"tip": "hata", "mesaj": f"Asistan hatası: {e}"}), 500
    return jsonify(sonuc)


@app.route("/api/asistan/onayla", methods=["POST"])
@login_required
def api_asistan_onayla():
    if not asistan_client:
        return jsonify({"tip": "hata", "mesaj": "Asistan için ANTHROPIC_API_KEY tanımlı değil."}), 500
    data = request.get_json(force=True) or {}
    gecmis = data.get("gecmis") or []
    hazir_sonuclar = data.get("hazir_sonuclar") or {}
    onay_bekleyen = data.get("onay_bekleyen") or []
    onaylandi = bool(data.get("onaylandi"))
    try:
        sonuc = asistan_dongu_devam(gecmis, session["user_id"], hazir_sonuclar, onay_bekleyen, onaylandi)
    except Exception as e:
        return jsonify({"tip": "hata", "mesaj": f"Asistan hatası: {e}"}), 500
    return jsonify(sonuc)


def _tek_seferlik_dly_alis_2026_11_13(conn):
    """DLY (DenizBank, hesap Murat) 75.672 adet alış, 13.11.2026 TEFAS fiyatı 6,588544 (tek seferlik)."""
    anahtar = "dly_alis_75672_2026_11_13"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    adet, fiyat, tarih, alissat = 75672.0, 6.588544, "2026-11-13", "Alış"
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "DLY", "FON", "Murat", "DenizBank", alissat, adet, fiyat,
          _islem_tutari(adet, fiyat, alissat, 0.0), tarih, 0.0))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("DLY", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_dly_alis_fiyat_duzelt_2026_11_13(conn):
    """13.11.2026 DLY 75.672 adet alışının fiyatı 6,6072930 olarak düzeltildi (tek seferlik)."""
    anahtar = "dly_alis_fiyat_duzelt_6_6072930_2026_11_13"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    yeni_fiyat = 6.6072930
    satirlar = conn.execute("""
        SELECT id, adet, alissat FROM islemler
        WHERE sembol='DLY' AND tur='FON' AND tarih='2026-11-13' AND alissat='Alış'
          AND adet=75672 AND hesap='Murat' AND araciKurum='DenizBank'
    """).fetchall()
    if not satirlar:
        return
    for r in satirlar:
        conn.execute("UPDATE islemler SET fiyat=?, tutar=? WHERE id=?",
                     (yeni_fiyat, _islem_tutari(r["adet"], yeni_fiyat, r["alissat"], 0.0), r["id"]))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_altin_s1_2026_11_23(conn):
    """ALTIN.S1 (Midas) 1.000 adet limit alış, 23.11.2026, ₺69,14 - toplam ₺69.140,00, komisyon yok (tek seferlik)."""
    anahtar = "altin_s1_alis_1000_2026_11_23"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap FROM islemler WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    hesap = (son["hesap"] if son else "") or ""
    sembol, tarih, adet, fiyat, alissat = "ALTIN.S1", "2026-11-23", 1000.0, 69.14, "Alış"
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, sembol, "BIST", hesap, "Midas", alissat, adet, fiyat,
          _islem_tutari(adet, fiyat, alissat, 0.0), tarih, 0.0))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 (sembol, tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


# ── Teknik Analiz sekmesi (teknik.py) ──
import teknik
teknik.kur(app, get_db, login_required, hesapla_portfoy)


def _tek_seferlik_smh_5_adet_2026_12_01(conn):
    """SMH 5 adet limit alış, 01.12.2026, $463,13 (toplam $2.315,65), komisyon $1,50 (tek seferlik)."""
    anahtar = "smh_5_adet_alis_463_13_2026_12_01"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 463.13, "2026-12-01", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "SMH", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("SMH", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_igv_5_adet_2026_12_01(conn):
    """IGV 5 adet limit alış, 01.12.2026, $99,51 (toplam $497,55), komisyon $1,50 (tek seferlik)."""
    anahtar = "igv_5_adet_alis_99_51_2026_12_01"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 99.51, "2026-12-01", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "IGV", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("IGV", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_spy_5_adet_2026_12_01(conn):
    """SPY 5 adet limit alış, 01.12.2026, $738,00 (toplam $3.690,00), komisyon $1,50 (tek seferlik)."""
    anahtar = "spy_5_adet_alis_738_2026_12_01"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 738.0, "2026-12-01", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "SPY", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("SPY", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_aapl_satis_2_adet_2026_12_01(conn):
    """AAPL 2 adet limit satış, 01.12.2026, $350,66 (toplam $701,32), komisyon $1,50 (tek seferlik)."""
    anahtar = "aapl_2_adet_satis_350_66_2026_12_01"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 2.0, 350.66, "2026-12-01", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "AAPL", "ABD", hesap, aracikurum, "Satış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Satış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("AAPL", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_qqqm_5_adet_2026_12_02(conn):
    """QQQM (Invesco NASDAQ 100 ETF) 5 adet limit alış, 02.12.2026, $274,65 (toplam $1.373,25), komisyon $1,50 (tek seferlik)."""
    anahtar = "qqqm_5_adet_alis_274_65_2026_12_02"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 274.65, "2026-12-02", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "QQQM", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("QQQM", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_smh_5_adet_2026_12_03(conn):
    """SMH 5 adet limit alış, 03.12.2026, $468,06 (5 adet toplam $2.340,30), komisyon $1,50 (tek seferlik)."""
    anahtar = "smh_5_adet_alis_468_06_2026_12_03"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 468.06, "2026-12-03", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "SMH", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("SMH", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_dram_10_adet_2026_12_03(conn):
    """DRAM 10 adet limit alış, 03.12.2026, $44,10 (10 adet toplam $441,00), komisyon $1,50 (tek seferlik)."""
    anahtar = "dram_10_adet_alis_44_10_2026_12_03"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 10.0, 44.10, "2026-12-03", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "DRAM", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("DRAM", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_igv_5_adet_2026_12_03(conn):
    """IGV 5 adet limit alış, 03.12.2026, $102,18 (toplam $510,90), komisyon $1,50 (tek seferlik)."""
    anahtar = "igv_5_adet_alis_102_18_2026_12_03"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute(
        "SELECT DISTINCT user_id FROM islemler WHERE tur='ABD'").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap, araciKurum FROM islemler WHERE user_id=? AND tur='ABD' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()
    hesap = son["hesap"] or ""
    aracikurum = son["araciKurum"] or "Midas"
    adet, fiyat, tarih, komisyon = 5.0, 102.18, "2026-12-03", _komisyon_hesapla("ABD")
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, "IGV", "ABD", hesap, aracikurum, "Alış", adet, fiyat,
          _islem_tutari(adet, fiyat, "Alış", komisyon), tarih, komisyon))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 ("IGV", tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


# ── ABD anlık fiyat: sayfa girişinde + borsa açıkken 2 saatte bir ─────────────
import threading as _abd_th
import time as _abd_time

_ABD_SON_DOSYA = os.path.join(os.path.dirname(DB_PATH), "abd_anlik_son.txt")
_ABD_KILIT_DOSYA = os.path.join(os.path.dirname(DB_PATH), "abd_anlik.lock")


def _abd_son_zaman():
    try:
        return float(open(_ABD_SON_DOSYA).read().strip())
    except Exception:
        return 0.0


def abd_anlik_guncelle(kaynak="sayfa"):
    """ABD hisse/ETF fiyatlarını TradingView'den tek istekte çekip fiyat_gecmisi'ne yazar."""
    from price_fetcher import fetch_abd_tradingview, _abd_islem_tarihi
    with get_db() as conn:
        semboller = [r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE tur='ABD'").fetchall()]
    if not semboller:
        return 0
    fiyatlar = fetch_abd_tradingview(semboller)
    tarih = _abd_islem_tarihi()
    with get_db() as conn:
        for s, f in fiyatlar.items():
            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                         (s, tarih, round(float(f), 4)))
        if kaynak != "sayfa":
            eksik = [s for s in semboller if s not in fiyatlar]
            conn.execute("INSERT INTO price_fetch_log (tarih, sonuc, detay) VALUES (?,?,?)",
                         (datetime.now(ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d %H:%M:%S"),
                          "TradingView", f"{len(fiyatlar)} ABD fiyatı güncellendi ({kaynak})."
                          + (f" Alınamayan: {','.join(eksik)}" if eksik else "")))
    try:
        with open(_ABD_SON_DOSYA, "w") as f:
            f.write(str(_abd_time.time()))
    except Exception:
        pass
    return len(fiyatlar)


def bist_anlik_guncelle(kaynak="sayfa"):
    """BIST hisse/sertifika fiyatlarını TradingView'den çekip fiyat_gecmisi'ne yazar (yalnızca seans saatinde)."""
    from price_fetcher import fetch_bist_tradingview
    tr = datetime.now(ZoneInfo("Europe/Istanbul"))
    if tr.weekday() >= 5 or not (10 * 60 <= tr.hour * 60 + tr.minute <= 18 * 60 + 30):
        return 0
    with get_db() as conn:
        semboller = [r["sembol"] for r in conn.execute(
            "SELECT DISTINCT sembol FROM islemler WHERE tur='BIST'").fetchall()]
    if not semboller:
        return 0
    fiyatlar = fetch_bist_tradingview(semboller)
    tarih = tr.strftime("%Y-%m-%d")
    with get_db() as conn:
        for s, f in fiyatlar.items():
            conn.execute("INSERT OR REPLACE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                         (s, tarih, round(float(f), 4)))
        if kaynak != "sayfa":
            eksik = [s for s in semboller if s not in fiyatlar]
            conn.execute("INSERT INTO price_fetch_log (tarih, sonuc, detay) VALUES (?,?,?)",
                         (tr.strftime("%Y-%m-%d %H:%M:%S"), "TradingView",
                          f"{len(fiyatlar)} BIST fiyatı güncellendi ({kaynak})."
                          + (f" Alınamayan: {','.join(eksik)}" if eksik else "")))
    return len(fiyatlar)


@app.before_request
def _abd_sayfa_girisi():
    """Ana sayfaya her girişte ABD fiyatlarını tazele (aynı dakika içinde tekrar çekmez)."""
    if request.endpoint != "dashboard" or request.method != "GET":
        return
    _abd_zamanlayici_baslat()
    if _abd_time.time() - _abd_son_zaman() < 60:
        return
    try:
        abd_anlik_guncelle("sayfa")
    except Exception:
        pass
    try:
        bist_anlik_guncelle("sayfa")
    except Exception:
        pass


def _abd_zamanlayici():
    """Borsa açıkken (NY 09:30–16:00, hafta içi) açılışta ve sonra 2 saatte bir,
    ayrıca kapanıştan hemen sonra bir kez günceller. Tek işçi çalıştırır (dosya kilidi)."""
    import fcntl
    try:
        kilit = open(_ABD_KILIT_DOSYA, "w")
        fcntl.flock(kilit, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        return  # başka bir işçi zamanlayıcıyı yürütüyor
    son_planli = None
    son_bist = None
    while True:
        try:
            ny = datetime.now(ZoneInfo("America/New_York"))
            if ny.weekday() < 5:
                dk = ny.hour * 60 + ny.minute
                acilis, kapanis = 9 * 60 + 30, 16 * 60
                slot = None
                if acilis <= dk < kapanis:
                    slot = (dk - acilis) // 120          # 09:30, 11:30, 13:30, 15:30
                elif kapanis + 2 <= dk < kapanis + 30:
                    slot = "kapanis"                     # 16:02 kapanış fiyatı
                if slot is not None:
                    anahtar = f"{ny.date()}-{slot}"
                    if anahtar != son_planli:
                        abd_anlik_guncelle("otomatik, borsa açık" if slot != "kapanis" else "otomatik, kapanış")
                        son_planli = anahtar
        except Exception:
            pass
        try:
            tr = datetime.now(ZoneInfo("Europe/Istanbul"))
            if tr.weekday() < 5:
                dk = tr.hour * 60 + tr.minute
                bslot = None
                if 10 * 60 <= dk < 18 * 60:
                    bslot = (dk - 10 * 60) // 120        # 10:00, 12:00, 14:00, 16:00
                elif 18 * 60 + 12 <= dk < 18 * 60 + 30:
                    bslot = "kapanis"                    # 18:12 kapanış (kapanış seansı sonrası)
                if bslot is not None:
                    banahtar = f"{tr.date()}-{bslot}"
                    if banahtar != son_bist:
                        bist_anlik_guncelle("otomatik, borsa açık" if bslot != "kapanis" else "otomatik, kapanış")
                        son_bist = banahtar
        except Exception:
            pass
        _abd_time.sleep(60)


_abd_zamanlayici_basladi = False


def _abd_zamanlayici_baslat():
    global _abd_zamanlayici_basladi
    if not _abd_zamanlayici_basladi:
        _abd_zamanlayici_basladi = True
        _abd_th.Thread(target=_abd_zamanlayici, daemon=True).start()


@app.before_request
def _abd_zamanlayici_her_istek():
    _abd_zamanlayici_baslat()


# gunicorn --preload: ana süreçte de başlat (istek gelmese bile çalışsın)
_abd_zamanlayici_baslat()


def _tek_seferlik_altin_s1_1000_2026_12_17(conn):
    """ALTIN.S1 (Midas) 1.000 adet limit alış, 17.12.2026, ₺66,25 - toplam ₺66.250,00, komisyon yok (tek seferlik)."""
    anahtar = "altin_s1_alis_1000_66_25_2026_12_17"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap FROM islemler WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    hesap = (son["hesap"] if son else "") or ""
    sembol, tarih, adet, fiyat, alissat = "ALTIN.S1", "2026-12-17", 1000.0, 66.25, "Alış"
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, sembol, "BIST", hesap, "Midas", alissat, adet, fiyat,
          _islem_tutari(adet, fiyat, alissat, 0.0), tarih, 0.0))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 (sembol, tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))


def _tek_seferlik_altin_s1_1000_2026_12_18(conn):
    """ALTIN.S1 (Midas) 1.000 adet limit alış, 18.12.2026 11:12, ₺66,12 - toplam ₺66.120,00, komisyon yok (tek seferlik)."""
    anahtar = "altin_s1_alis_1000_66_12_2026_12_18"
    conn.execute("CREATE TABLE IF NOT EXISTS tek_seferlik_gocler (ad TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM tek_seferlik_gocler WHERE ad=?", (anahtar,)).fetchone():
        return
    uids = [r["user_id"] for r in conn.execute("SELECT DISTINCT user_id FROM islemler").fetchall()]
    if len(uids) != 1:
        return
    uid = uids[0]
    son = conn.execute(
        "SELECT hesap FROM islemler WHERE user_id=? AND sembol='ALTIN.S1' ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    if not son:
        son = conn.execute(
            "SELECT hesap FROM islemler WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    hesap = (son["hesap"] if son else "") or ""
    sembol, tarih, adet, fiyat, alissat = "ALTIN.S1", "2026-12-18", 1000.0, 66.12, "Alış"
    conn.execute("""
        INSERT INTO islemler (user_id,sembol,tur,hesap,araciKurum,alissat,adet,fiyat,tutar,tarih,komisyon)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (uid, sembol, "BIST", hesap, "Midas", alissat, adet, fiyat,
          _islem_tutari(adet, fiyat, alissat, 0.0), tarih, 0.0))
    conn.execute("INSERT OR IGNORE INTO fiyat_gecmisi (sembol, tarih, fiyat) VALUES (?,?,?)",
                 (sembol, tarih, fiyat))
    conn.execute("INSERT INTO tek_seferlik_gocler (ad) VALUES (?)", (anahtar,))
