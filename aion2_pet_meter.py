"""AION2 Pet Meter - overlay des âmes de familier pour Aion 2, synchronisé avec Aion 2 Todo.

Basé sur AION2-pet-tracker (licence MIT, voir THIRD_PARTY_NOTICES.md). Ajouts : interface
en français, clé de synchro et envoi automatique des âmes à https://aion2-todo-7275.azurewebsites.net.

--- Notes d'origine (AION2-pet-tracker) ---
AION2 pet tracker - оверлей очков духа (питомцев) для Aion 2.

Слушает трафик игры через Npcap (только чтение) и показывает прогресс
по монстрам, которых вы убиваете.

  python aion2_pet_tracker.py                  - оверлей
  python aion2_pet_tracker.py --selftest       - проверка окружения (результат в логе)
  python aion2_pet_tracker.py --replay F.jsonl - прогнать запись tools/aion2_capture.py

Реальные значения приходят от сервера при входе персонажа в мир,
поэтому запускайте оверлей до входа (или перезайдите персонажем).
Между запусками состояние хранится в aion2_pet_tracker_state.json.

Управление: перетаскивание ЛКМ, ПКМ по строке - переименовать/скрыть,
ПКМ по заголовку - меню.
"""
import json, os, queue, struct, sys, threading, time, webbrowser

import lz4.block

FROZEN = getattr(sys, "frozen", False)  # собран в exe (PyInstaller)
# файлы, вшитые в сборку (общий список имён), и папка с данными пользователя
RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))


APP_NAME = "AION2 Pet Meter"
SYNC_URL = os.environ.get("AION2_TODO_URL", "https://aion2-todo-7275.azurewebsites.net") + "/api/sync/pets"
DAILY_URL = SYNC_URL.rsplit("/api/", 1)[0] + "/api/sync/daily"  # récoltes et Kinah du jour (tâches du jour d'Aion 2 Todo)
BUG_URL = SYNC_URL.rsplit("/api/", 1)[0] + "/api/sync/bug"  # « Signaler un bug » (⋯ → Outils)
SETTINGS_URL = SYNC_URL.rsplit("/api/", 1)[0] + "/api/sync/settings/pet-meter"  # réglages suivis entre tes PC


def app_version():
    try:
        return open(os.path.join(RES_DIR, "version.txt"), encoding="utf-8").read().strip() or "dev"
    except OSError:
        return "dev"


VERSION = app_version()


def data_dir():
    """Рядом с программой; если туда нельзя писать - в %LOCALAPPDATA%\\AION2-pet-tracker."""
    try:
        probe = os.path.join(APP_DIR, ".write_test")
        open(probe, "w").close()
        os.remove(probe)
        return APP_DIR
    except OSError:
        d = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter")
        os.makedirs(d, exist_ok=True)
        return d


DATA_DIR = data_dir()
STATE_FILE = os.path.join(DATA_DIR, "aion2_pet_meter_state.json")
HISTORY_FILE = os.path.join(DATA_DIR, "combat_history.json")  # combats gardés pour la fenêtre Historique
LOG_FILE = os.path.join(DATA_DIR, "aion2_pet_meter.log")
NAMES_FILE = os.path.join(RES_DIR, "data", "names.json")
NPC_PETS_FILE = os.path.join(RES_DIR, "data", "npc_pets.json")  # créature -> familier (catalogue Aion 2 Todo)  # имена питомцев, общие для всех игроков
_OLD_STATE = os.path.join(DATA_DIR, "aion2_spirits_state.json")  # файл первых версий
if not os.path.exists(STATE_FILE) and os.path.exists(_OLD_STATE):
    os.replace(_OLD_STATE, STATE_FILE)
NPCAP_URL = "https://npcap.com/#download"
RELEASES_PAGE = "https://github.com/Tomtoxi44/aion2-pet-meter/releases"

if sys.stderr is None:  # exe без консоли: библиотеки пишут предупреждения в stderr
    sys.stderr = sys.stdout = open(os.devnull, "w")

REQ = [5, 25, 75]  # очков для уровней 1, 2, 3
MAX_LEVEL = len(REQ)

OP_STATE = b"\x00\x90"  # при входе в мир: уровни и очки по всем монстрам
OP_GAIN = b"\x0d\x90"   # убийство: id питомца (вида монстра) + полученные очки
OP_LZ4 = b"\xff\xff"    # сжатая пачка пакетов
# Familier au max : le jeu ne donne plus d'âmes mais des cristaux d'espèce, sans dire de quel monstre.
# On retrouve le monstre par sa mort, juste avant : apparition (code de la créature) puis mort.
OP_SPAWN = b"\x41\x36"    # apparition d'un monstre : <entité varint> ... <code u24> 00 (00|40) 02
OP_DEATH = b"\x42\x36"    # mort : <entité varint> <varint> <raison varint>
OP_CRYSTAL = b"\x11\x90"  # cristaux d'espèce (familier au max) : 01 <espèce u8> <quantité u32>
CRYSTAL_WINDOW = 3.0        # secondes entre la mort et les cristaux
CRYSTAL_GENUS = {1: "fera", 2: "cogni"}  # octet d'espèce observé ; Natura / Varian pas encore vus
# Kinah : le serveur renvoie le solde de la pile de Kinah après chaque kill qui en rapporte.
OP_ITEM = b"\x1b\x56"    # nouvelle quantité d'une pile d'inventaire : 01 ... <objet 4 octets> <quantité u64>
KINA_ITEM = bytes.fromhex("3f337037")
KINA_NUM = int.from_bytes(KINA_ITEM, "little")  # 930100031, n° d'objet des Kinah
OP_SELF = b"\x33\x36"    # ton perso, à chaque entrée dans une zone : <entité varint> ... <long. u8> <nom>
KINA_WINDOW = 5.0         # secondes entre une mort et les Kinah, pour ne compter que ceux des monstres
KINA_CAP = 1_000_000      # plafond quotidien des Kinah de monstres (serveurs Global / EU)
GATHER_CAP = 1_000        # récoltes par jour et par serveur (notes du 28/10/2026)
GATHER_NEAR = 0.9         # dès 90 % du plafond, la vue Récolte passe en alerte
PET_RUN_GAP = 20.0        # familiers en mode discret : une pause plus longue entre deux âmes commence une nouvelle série
FARM_MIN_SECONDS = 60.0   # rendement de la session : pas de chiffre par heure pendant la première minute (trop instable)
# Récolte (enregistrements du 28/10/2026) : le compteur du jour de la limite, tenu par le serveur (récoltes commencées,
# ratées comprises), arrive à l'entrée en jeu puis à chaque récolte commencée ; le résultat de chaque récolte ensuite.
OP_GATHER = b"\x33\x8d"        # ta récolte : <résultat u8 : 0 réussie> <u8> <filon varint> <objet 4 octets> <quantité u32>
OP_GATHER_LOGIN = b"\xa7\xff"  # à l'entrée en jeu, avant ton perso : <récoltes du jour u64> <heure ms u64>
OP_GATHER_TALLY = b"\xa8\xff"  # à chaque récolte commencée : <récoltes du jour u64> <heure ms u64>
# Ressources de récolte par numéro d'objet du jeu (les 4 octets « objet » de 33 8d, en u32 little-endian) : (fr, en, ru).
# Numéros d'après aion2hub.com, noms du jeu d'après metabot.gg (30/10/2026). Le dernier chiffre est le rang : une récolte
# supérieure donne l'objet suivant (610620013 Minerai d'orichalque → 610620014 … d'une grande pureté).
GATHER_ITEMS = {
    610610013: ("Od", "Odyle", "Эфир"),
    610610014: ("Od d'une grande pureté", "Fine Odyle", "Эфир высокой чистоты"),
    610610015: ("Od pur", "Pure Odyle", "Чистый эфир"),
    610610016: ("Od éclatant", "Radiant Odyle", "Сияющий эфир"),
    610620013: ("Minerai d'orichalque", "Orichalcum Ore", "Орихарконовая руда"),
    610620014: ("Minerai d'orichalque d'une grande pureté", "Fine Orichalcum Ore", "Орихарконовая руда высокой чистоты"),
    610620015: ("Minerai d'orichalque pur", "Pure Orichalcum Ore", "Чистая орихарконовая руда"),
    610620016: ("Minerai d'orichalque éclatant", "Radiant Orichalcum Ore", "Сияющая орихарконовая руда"),
    610650011: ("Bois d'Yggdrasil", "Yggdrasil Log", "Древесина Иггдрасиля"),
    610650012: ("Bois d'Asvata", "Asvata Log", "Асватовая древесина"),
    610650013: ("Bois d'Yggdrasil d'une grande pureté", "Fine Yggdrasil Log", "Древесина Иггдрасиля высокой чистоты"),
    610650014: ("Bois d'Asvata d'une grande pureté", "Fine Asvata Log", "Асватовая древесина высокой чистоты"),
    610650015: ("Bois d'Yggdrasil pur", "Pure Yggdrasil Log", "Чистая древесина Иггдрасиля"),
    610650016: ("Bois d'Asvata pur", "Pure Asvata Log", "Чистая асватовая древесина"),
    610650017: ("Bois d'Yggdrasil éclatant", "Radiant Yggdrasil Log", "Сияющая древесина Иггдрасиля"),
    610650018: ("Bois d'Asvata éclatant", "Radiant Asvata Log", "Сияющая асватовая древесина"),
    610660025: ("Saphir brut", "Sapphire Gemstone", "Самородок сапфира"),
    610660026: ("Diamant brut", "Diamond Gemstone", "Самородок алмаза"),
    610660027: ("Rubis brut", "Ruby Gemstone", "Самородок рубина"),
    610660028: ("Saphir brut d'une grande pureté", "Fine Sapphire Gemstone", "Самородок сапфира высокой чистоты"),
    610660029: ("Diamant brut d'une grande pureté", "Fine Diamond Gemstone", "Самородок алмаза высокой чистоты"),
    610660030: ("Rubis brut d'une grande pureté", "Fine Ruby Gemstone", "Самородок рубина высокой чистоты"),
    610660031: ("Saphir brut pur", "Pure Sapphire Gemstone", "Чистый самородок сапфира"),
    610660032: ("Diamant brut pur", "Pure Diamond Gemstone", "Чистый самородок алмаза"),
    610660033: ("Rubis brut pur", "Pure Ruby Gemstone", "Чистый самородок рубина"),
    610660034: ("Saphir brut éclatant", "Radiant Sapphire Gemstone", "Сияющий самородок сапфира"),
    610660035: ("Diamant brut éclatant", "Radiant Diamond Gemstone", "Сияющий самородок алмаза"),
    610660036: ("Rubis brut éclatant", "Radiant Ruby Gemstone", "Сияющий самородок рубина"),
    610670041: ("Aria", "Aria", "Вереск"),
    610670042: ("Targena", "Targena", "Полынь"),
    610670043: ("Azpha", "Azpha", "Астильба"),
    610670044: ("Calendula", "Calendula", "Календула"),
    610670045: ("Aria fraîche", "Fresh Aria", "Свежий вереск"),
    610670046: ("Targena fraîche", "Fresh Targena", "Свежая полынь"),
    610670047: ("Azpha fraîche", "Fresh Azpha", "Свежая астильба"),
    610670048: ("Calendula fraîche", "Fresh Calendula", "Свежая календула"),
    610680043: ("Coriolus", "Coriolus", "Кориолус"),
    610680044: ("Kukuru", "Kukuru", "Кукур"),
    610680045: ("Méla", "Mela", "Мелла"),
    610680047: ("Inina", "Inina", "Шери"),
    610680048: ("Cypri", "Cypri", "Килли"),
    610680049: ("Morfa", "Morfa", "Морфа"),
    610680050: ("Ohkra", "Ohkra", "Окра"),
    610680051: ("Raydam", "Raydam", "Рейдам"),
    610680053: ("Conide", "Conide", "Конидэ"),
    610680054: ("Pujery", "Pujery", "Фуджери"),
}
# Joueurs autour de toi (enregistrement du 28/10/2026) : nom et puissance de combat, pour le tableau de combat.
OP_PLAYER = b"\x45\x36"   # un joueur apparaît : <entité varint> ... <long. u8> <nom> ... f4 cb 1f ... <puissance u32> (fin)
OP_POWER = b"\x56\x36"    # ta puissance de combat : <puissance u64> <u64>
GATHER_READY = True
TABS_H = 26               # hauteur des onglets Familiers / Récolte
HIDDEN_ALPHA = 0.02       # overlay caché (masquage auto) : presque invisible, il reçoit encore le survol
HIDE_DELAYS = (3, 5, 10, 30, 60)  # secondes sans butin avant de se cacher (menu Masquage auto)
DAILY_RESET_H = 7         # reset quotidien à 07:00 UTC (comme Aion 2 Todo)
WEEKLY_RESET_DAY = 2      # reset hebdomadaire le mercredi (lundi = 0), à la même heure


LOG_MAX = 1_000_000     # au-delà, le journal est raccourci…
LOG_KEEP = 200_000      # … à ses dernières lignes
RECORDINGS_KEEP = 3     # enregistrements perception-*.jsonl.gz gardés (les plus récents)
_log_writes = [0]


def trim_log():
    """Garde la fin du journal s'il dépasse LOG_MAX (il grossissait sans fin)."""
    try:
        if os.path.getsize(LOG_FILE) <= LOG_MAX:
            return
        with open(LOG_FILE, "rb") as f:
            f.seek(-LOG_KEEP, os.SEEK_END)
            tail = f.read()
        tail = tail[tail.find(b"\n") + 1:]
        with open(LOG_FILE, "wb") as f:
            f.write(tail)
    except OSError:
        pass


def log(*a):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ") + " ".join(map(str, a)) + "\n")
    _log_writes[0] += 1
    if _log_writes[0] % 500 == 0:
        trim_log()


_log_last = {}  # clé -> (heure de la dernière ligne écrite, répétitions tues depuis)


def log_rare(key, *a, every=600):
    """Message qui peut se répéter pendant le jeu (paquet illisible, trou dans le flux, site hors ligne…) : écrit au plus
    une fois toutes les `every` secondes, avec le nombre de répétitions tues entre-temps. Le journal ne grossit pas et le
    disque n'est pas sollicité pendant que tu joues."""
    now = time.time()
    last, skipped = _log_last.get(key, (0.0, 0))
    if now - last < every:
        _log_last[key] = (last, skipped + 1)
        return
    _log_last[key] = (now, 0)
    log(*a, *([f"(+{skipped} fois depuis)"] if skipped else []))


def note_data_dir():
    """Le dossier de données (à côté de l'exe quand on peut y écrire) noté dans %LOCALAPPDATA%\\AION2-pet-meter\\data_dir.txt :
    Aion 2 Builder y retrouve ta clé Aion 2 Todo sans que tu la recolles. Réécrit seulement s'il a changé."""
    try:
        d = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter")
        path = os.path.join(d, "data_dir.txt")
        try:
            with open(path, encoding="utf-8") as f:
                if f.read().strip() == DATA_DIR:
                    return
        except OSError:
            pass
        os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(DATA_DIR)
    except OSError as e:
        log_rare("data_dir", "data_dir.txt :", repr(e))


def tidy(all_fights=False):
    """Ménage au lancement : journal raccourci, seuls les derniers enregistrements gardés, et les combats ordinaires
    (packs de monstres) des versions d'avant retirés du dossier des combats, sauf si on les garde tous."""
    trim_log()
    note_data_dir()
    try:
        recordings = sorted(n for n in os.listdir(DATA_DIR) if n.startswith("perception-") and n.endswith(".jsonl.gz"))
        for name in recordings[:-RECORDINGS_KEEP]:
            os.remove(os.path.join(DATA_DIR, name))
    except OSError:
        pass
    if all_fights or not os.path.isdir(FIGHTS_DIR):
        return
    for name in os.listdir(FIGHTS_DIR):
        path = os.path.join(FIGHTS_DIR, name)
        try:
            with open(path, encoding="utf-8") as f:
                fight = json.load(f)
            kind = fight.get("kind")
            if kind is None:  # avant la v0.7.3 : même règle que le Builder (mannequin, ou cible principale ≥ 25 s et ≥ 50 %)
                target = fight.get("target") or {}
                kind = ("dummy" if target.get("code") in TRAINING_DUMMIES else
                        "boss" if target.get("code") and fight.get("duration", 0) >= BOSS_MIN_SPAN
                        and target.get("damage", 0) >= BOSS_MIN_SHARE * fight.get("damage", 0) else "other")
            if kind == "other":
                os.remove(path)
        except (OSError, ValueError):
            pass


def npcap_installed():
    """Npcap ставит wpcap.dll в System32\\Npcap; без него перехват невозможен."""
    sysdir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "Npcap")
    return os.path.isfile(os.path.join(sysdir, "wpcap.dll"))


# Языки клиента Aion 2 (папки L10N\Text): имена питомцев у каждого свои.
GAME_LANGS = {"en": "English", "ru": "Русский", "de": "Deutsch", "fr": "Français",
              "es": "Español", "pt": "Português", "ko": "한국어", "ja": "日本語"}


def load_shared_names():
    """{язык: {id: имя}} из общего файла, вшитого в сборку."""
    try:
        d = json.load(open(NAMES_FILE, encoding="utf-8"))
        return {lang: {int(k): v for k, v in names.items()} for lang, names in d.items()}
    except Exception:
        return {}


# ---------------------------------------------------------------- протокол

def read_varint(b, i):
    v = s = 0
    while True:
        if i >= len(b):
            raise IndexError
        x = b[i]; i += 1
        v |= (x & 0x7F) << s; s += 7
        if not x & 0x80:
            return v, i


def split_frames(buf):
    """Режет буфер на кадры. Возвращает (кадры, остаток) или (кадры, None) при мусоре."""
    i, out = 0, []
    while i < len(buf):
        try:
            n, j = read_varint(buf, i)
        except IndexError:
            break
        total = n - 4 + (j - i)
        if total < (j - i) + 2 or total > 4_000_000:
            return out, None
        if i + total > len(buf):
            break
        out.append(buf[i:i + total])
        i += total
    return out, buf[i:]


def unpack(frame):
    """Разворачивает сжатые кадры; отдаёт (opcode, payload)."""
    _, j = read_varint(frame, 0)
    op, body = frame[j:j + 2], frame[j + 2:]
    if op == OP_LZ4:
        size = int.from_bytes(body[:4], "little")
        try:
            raw = lz4.block.decompress(body[4:], uncompressed_size=size)
        except Exception as e:
            log_rare("lz4", "lz4:", e)
            return
        inner, _ = split_frames(raw)
        for f in inner:
            yield from unpack(f)
    else:
        yield op, body


def parse_state(p):
    _, i = struct.unpack_from("<I", p, 0)[0], 4
    n1, i = read_varint(p, i)
    levels = {}
    for _ in range(n1):
        mid, mid2, lvl = struct.unpack_from("<III", p, i); i += 12
        if mid != mid2 or lvl > 10:
            raise ValueError("уровни: неожиданный формат")
        levels[mid] = lvl
    n2, i = read_varint(p, i)
    points = {}
    for _ in range(n2):
        mid, pts = struct.unpack_from("<II", p, i); i += 8
        points[mid] = pts
    return levels, points


def parse_spawn(p):
    """(entité, code de la créature) ou None."""
    eid, i = read_varint(p, 0)
    for k in range(i + 3, min(len(p) - 2, i + 60)):
        if p[k] == 0 and p[k + 1] in (0x00, 0x40) and p[k + 2] == 0x02:
            return eid, p[k - 3] | p[k - 2] << 8 | p[k - 1] << 16
    return None


def parse_max_hp(p):
    """PV max d'une créature qui apparaît (41 36), ou None : après le code et la position, <PV varint> <PV max varint>
    suivis de 64 00 00 00 64 00 00 00 (boss : 8 208 000 PV, premier relevé 8 040 938, enregistrement du 28/10/2026)."""
    _, i = read_varint(p, 0)
    start = next((k + 3 for k in range(i + 3, min(len(p) - 2, i + 60)) if p[k] == 0 and p[k + 1] in (0x00, 0x40) and p[k + 2] == 0x02), None)
    if start is None:
        return None
    for j in range(start, min(len(p) - 10, start + 40)):
        try:
            hp, k = read_varint(p, j)
            top, k = read_varint(p, k)
        except IndexError:
            return None
        if hp == top >= 10_000 and p[k:k + 8] == b"\x64\x00\x00\x00\x64\x00\x00\x00":
            return top
    return None


def parse_owner(p):
    """(invocation, maître) d'une apparition (41 36), ou None : après 8 octets ff et 8 octets, l'entité qui suit est
    l'apparu lui-même, ou le maître pour une invocation."""
    eid, _ = read_varint(p, 0)
    k = p.find(b"\xff" * 8)
    if k < 0 or k + 17 > len(p):
        return None
    owner, _ = read_varint(p, k + 16)
    return (eid, owner) if owner != eid else None


def parse_player(p):
    """(entité, nom, puissance de combat ou None) d'un joueur qui apparaît près de toi (45 36), ou None. La puissance
    est 11 octets après le dernier f4 cb 1f, vers la fin du message."""
    name, _ = parse_self(p)
    if not name:
        return None
    k = p.rfind(b"\xf4\xcb\x1f")
    power = int.from_bytes(p[k + 11:k + 15], "little") if 0 <= k and k + 15 <= len(p) else 0
    return read_varint(p, 0)[0], name, (power if 1_000 <= power < 10_000_000 else None)


def parse_death(p):
    eid, _ = read_varint(p, 0)
    return eid


def parse_crystal(p):
    """(espèce, quantité) ou None."""
    if len(p) < 6 or p[0] != 1:
        return None
    amount = int.from_bytes(p[2:6], "little")
    return (p[1], amount) if 0 < amount < 1000 else None


def parse_kina(p):
    """Solde de Kinah du sac, ou None si la pile n'est pas celle des Kinah du sac (p[23] : conteneur ; le coffre aussi
    peut garder des Kinah)."""
    if len(p) < 24 or p[0] != 1 or p[11:15] != KINA_ITEM or p[23] != 1:
        return None
    return int.from_bytes(p[15:23], "little")


def parse_self(p):
    """(nom, serveur) de ton perso : chaîne préfixée par sa longueur juste après l'entité, puis le n° de serveur (u16)."""
    _, pos = read_varint(p, 0)
    for k in range(pos, min(pos + 12, len(p))):
        n = p[k]
        if 1 <= n <= 32 and k + 1 + n <= len(p):
            try:
                name = p[k + 1:k + 1 + n].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if name.isalnum():
                end = k + 1 + n
                return name, (int.from_bytes(p[end:end + 2], "little") if end + 2 <= len(p) else None)
    return None, None


def parse_gather(p):
    """(objet, quantité, ratée, supérieure) d'une de tes récoltes, ou None. Résultat (1er octet) : 0 réussie, 1 réussie au
    rang supérieur (l'objet du rang au-dessus, ajouté à l'inventaire), 2 ratée (quantité 0, rien ajouté) ; enregistrement du
    29/10/2026. Une récolte n'est ratée que sans objet : le 1 n'est pas un échec."""
    if len(p) < 12:
        return None
    _, i = read_varint(p, 2)
    if i + 8 > len(p):
        return None
    qty = int.from_bytes(p[i + 4:i + 8], "little")
    failed = qty == 0 or p[0] == 2
    return (p[i:i + 4].hex(), qty, failed, p[0] == 1 and not failed) if qty < 10_000 else None


def game_day(t=None):
    """Jour de jeu (le reset quotidien est à 07:00 UTC)."""
    return time.strftime("%Y-%m-%d", time.gmtime((t or time.time()) - DAILY_RESET_H * 3600))


def game_week(t=None):
    """Semaine de jeu : la date (UTC) du mercredi où elle commence (reset hebdomadaire le mercredi à 07:00 UTC, comme Aion 2
    Todo)."""
    t = (t or time.time()) - DAILY_RESET_H * 3600
    return time.strftime("%Y-%m-%d", time.gmtime(t - (time.gmtime(t).tm_wday - WEEKLY_RESET_DAY) % 7 * 86400))


def load_npc_pets():
    try:
        d = json.load(open(NPC_PETS_FILE, encoding="utf-8"))["npcs"]
        return {int(k): [(int(pid), g) for pid, g in v] for k, v in d.items()}
    except Exception as e:
        log("npc_pets:", repr(e))
        return {}


def parse_gain(p):
    kind, mid, amount = struct.unpack_from("<BII", p, 0)
    return kind, mid, amount


class Stream:
    """Сборка TCP-потока сервер->клиент с учётом повторов и перестановок."""
    MASK, HALF = 0xFFFFFFFF, 0x80000000

    def __init__(self):
        self.next = None
        self.pending = {}
        self.buf = b""
        self.resync = True  # захват мог начаться с середины кадра
        self.used = 0       # n° du dernier paquet reçu (Decoder.segments) : un flux muet depuis longtemps est oublié

    def add(self, seq, data):
        if self.next is None:
            self.next = seq
        if len(data) > len(self.pending.get(seq, b"")):
            self.pending[seq] = data
        out = bytearray()
        moved = True
        while moved:
            moved = False
            for s in list(self.pending):
                d = (s - self.next) & self.MASK
                if d != 0 and d < self.HALF:
                    continue
                dat = self.pending.pop(s)
                skip = 0 if d == 0 else (self.next - s) & self.MASK
                if skip < len(dat):
                    out += dat[skip:]
                    self.next = (self.next + len(dat) - skip) & self.MASK
                    moved = True
        if len(self.pending) > 8:  # сегмент потерян при захвате: перескакиваем дырку
            log_rare("gap", "gap, resync")
            self.buf, self.resync = b"", True
            self.next = min(self.pending, key=lambda s: (s - self.next) & self.MASK)
            return self.add(self.next, self.pending.pop(self.next))
        self.buf += bytes(out)
        if self.resync:
            off = find_sync(self.buf)
            if off is None:
                if len(self.buf) > 65536:
                    self.buf = b""
                return []
            self.buf, self.resync = self.buf[off:], False
        frames, rest = split_frames(self.buf)
        if rest is None:
            self.buf, self.resync = b"", True
            return frames
        self.buf = rest  # (les codes vus vont dans KNOWN_OPS : Decoder.segment, qui lit déjà le code de chaque message)
        return frames


# Коды операций, встречавшиеся в потоке; пополняется на лету. По ним после
# потери сегмента находим начало следующего кадра.
KNOWN_OPS = {bytes.fromhex(h) for h in (
    "0036 1d37 1c37 0438 008d 0238 0638 1a37 1b37 4b36 0338 0138 3b38 3d38 2a37 0191 2937 8456 "
    "2a38 218d ffff 2b38 2c38 1b56 3538 4738 4136 1838 1938 0336 3438 3138 1f56 4a36 3436 4236 "
    "1e56 4736 1f37 2156 2037 0d90 3237 048d 2237 3536 0090 1190").split()}


def find_sync(buf, need=8):
    """Смещение, с которого подряд идут need кадров с известными кодами
    (или кадры с известными кодами ровно до конца буфера)."""
    n = len(buf)
    for off in range(n):
        i, good = off, 0
        while good < need:
            try:
                ln, j = read_varint(buf, i)
            except IndexError:
                break
            total = ln - 4 + (j - i)
            if total < (j - i) + 2 or buf[j:j + 2] not in KNOWN_OPS:
                good = -1
                break
            if i + total > n:
                break
            i += total
            good += 1
        if good >= need or (good > 0 and i == n):
            return off
    return None


class Recorder:
    """Enregistrement de diagnostic, lancé depuis le menu : les messages du serveur tels que le Pet Meter les lit
    déjà (décompressés), avec l'heure, dans un .jsonl.gz du dossier de données. Sert à trouver comment le jeu
    décrit la perception d'espèce. Rien n'est envoyé : le fichier reste sur le PC."""
    DURATION = 5 * 60
    # Dernière entrée en jeu, gardée en mémoire même sans enregistrement (c'est là que le jeu envoie les collections) :
    # les BACK secondes avant le message 00 90 et les AFTER secondes après. Écrite en tête du prochain enregistrement.
    BACK, AFTER = 15, 45
    # Plafonds en mémoire (taille des messages + ~100 octets par message pour Python) : les dernières secondes retenues en
    # attendant une entrée en jeu, et l'entrée en jeu gardée (sa salve d'arrivée d'abord, puis la suite tant qu'il y a la
    # place) ; une ville bondée envoyait bien plus que d'habitude, et l'entrée en jeu restait en mémoire toute la session.
    RECENT_BYTES, LOGIN_BYTES = 2_000_000, 6_000_000

    def __init__(self):
        import collections
        self.lock = threading.Lock()
        self.f = self.path = None
        self.t0 = self.until = 0.0
        self.marks = 0
        self.recent = collections.deque()  # (heure, opcode, message) des dernières secondes
        self.recent_bytes = 0
        self.login = None                  # entrée en jeu gardée
        self.login_bytes = 0
        self.login_until = 0.0

    def keep(self, op, p):
        """Hors enregistrement : garde les dernières secondes, et l'entrée en jeu complète quand elle passe."""
        now = time.time()
        if self.login is not None and now < self.login_until:
            if self.login_bytes < self.LOGIN_BYTES:
                self.login.append((now, op, p))
                self.login_bytes += len(p) + 100
            return
        self.recent.append((now, op, p))
        self.recent_bytes += len(p) + 100
        while self.recent and (now - self.recent[0][0] > self.BACK or self.recent_bytes > self.RECENT_BYTES):
            self.recent_bytes -= len(self.recent.popleft()[2]) + 100
        if op == OP_STATE:
            self.login = list(self.recent)
            self.login_bytes = self.recent_bytes
            self.login_until = now + self.AFTER

    @property
    def active(self):
        return self.f is not None

    def remaining(self):
        return max(0, int(self.until - time.time())) if self.f else 0

    def start(self):
        import gzip
        with self.lock:
            if self.f:
                return
            self.path = os.path.join(DATA_DIR, time.strftime("perception-%Y%m%d-%H%M%S.jsonl.gz"))
            self.f = gzip.open(self.path, "wt", encoding="utf-8")
            self.t0, self.marks = time.time(), 0
            self.until = self.t0 + self.DURATION
            login = list(self.login or [])
            self.f.write(json.dumps({"version": VERSION, "start": time.strftime("%Y-%m-%d %H:%M:%S"), "login": len(login)}) + "\n")
            # La dernière entrée en jeu d'abord (heures négatives : avant le début de l'enregistrement).
            for t, op, p in login:
                self.f.write(json.dumps({"t": round(t - self.t0, 3), "op": op.hex(), "p": p.hex(), "login": 1}) + "\n")
        log("enregistrement :", self.path, "| entrée en jeu gardée :", len(login), "messages")

    def mark(self):
        with self.lock:
            if self.f:
                self.marks += 1
                self.f.write(json.dumps({"t": round(time.time() - self.t0, 3), "mark": self.marks}) + "\n")

    def conns(self, seen):
        """Pendant un enregistrement : les connexions du jeu (port distant, et si le Pet Meter les lit), notées à chaque
        changement. Sert à voir par où passe une fenêtre du jeu (hôtel des ventes…). Ni adresse ni contenu."""
        with self.lock:
            if self.f:
                self.f.write(json.dumps({"t": round(time.time() - self.t0, 3), "conns": seen}) + "\n")

    def frame(self, op, p):
        if not self.f:  # le cas courant, sans verrou
            self.keep(op, p)
            return
        with self.lock:
            if self.f:
                self.f.write(json.dumps({"t": round(time.time() - self.t0, 3), "op": op.hex(), "p": p.hex()}) + "\n")

    def stop(self):
        with self.lock:
            if self.f:
                self.f.close()
                self.f = None
                log("enregistrement terminé :", self.path)


RECORDER = Recorder()


# ---------------------------------------------------------------- combats

OP_HIT = b"\x04\x38"    # un coup : <cible> <switch> <varint> <attaquant> <sort u32> <octet> <type> ... (voir docs/PROTOCOL.md)
OP_CAST = b"\x02\x38"   # un lancer : <lanceur> 00 <sort u32> ...
OP_STATS = b"\x4a\x36"  # tes stats qui changent : <ton entité varint> <n varint> n × (<id u16> <valeur i32>) <u32> <u32>
OP_SHEET = b"\x49\x36"  # ta fiche de stats complète, une fois à la connexion : 00 00 <n varint> n × (<id u16> <valeur i32>) <u32> <u32>
OP_MAP = b"\x21\x36"    # chargement d'une carte : <u32> <carte u32> ... (un donjon garde la même d'un boss à l'autre)
FIGHT_GAP = 15.0        # secondes sans coup donné : le combat est fini (ou tout de suite, à la mort de la cible principale)
MAIN_MIN_SHARE = 0.2    # cible principale : la plus grosse de celles qui ont pris au moins 20 % de tes dégâts sur ta plus frappée
CAST_LOG_MAX = 600      # lancers datés gardés par joueur et par combat (rotation des joueurs du groupe)
BOSS_HITS_MAX = 3000    # coups de monstres gardés par combat (qui le boss frappe : aggro)
AGGRO_WINDOW = 0.6      # coups d'un même sort du boss à moins de 0,6 s : un seul lancer (de zone s'il touche plusieurs joueurs)
AGGRO_SHOW = 4.0        # l'alerte de perte d'aggro reste 4 s dans la vue Combat
MAIN_GROUP_SHARE = 0.5  # … et au moins la moitié des dégâts du groupe de la plus frappée par le groupe (pas un objet à gros PV)
PRE_TARGETS = 300       # cibles retenues hors combat (coups des autres), pour reprendre leur combat si tu le rejoins
TARGET_IDLE = 60.0      # vue Combat : pendant un combat qui dure, une cible que personne n'a frappée depuis 60 s est oubliée
FIGHT_MAX_TARGETS = 200  # combat écrit : à 200 cibles différentes, c'est un farm sans pause (jamais un boss) : il est clos
FIGHT_MIN_HITS = 10     # en dessous : pas un combat (un monstre achevé en passant)
FIGHT_MIN_SECONDS = 10
FIGHTS_KEEP = 30        # combats gardés dans le dossier (Aion 2 Builder en garde 20 par perso)
TRAINING_DUMMIES = {2400032}  # mannequins d'entraînement (code de créature)
# Noms des boss (code de créature) : guides publics (allthings.how, bo3.gg, wikily.gg), rattachés aux codes d'après l'ordre
# des combats ; False = probable, affiché avec « ? » tant que l'utilisateur ne l'a pas confirmé en jeu (page Besoins).
BOSS_NAMES = {
    2300311: ("Red Spark Ignus", False), 2300312: ("Black Smoke Murute", False), 2300371: ("Désir de Kromede", True),  # Temple du feu
    2300908: ("Siliator of Deceit", False), 2300909: ("Ruthilis of Pain", False),  # Shattered Arkanis
}


def boss_title(code, L):
    """Titre d'un combat : mannequin, nom du boss s'il est connu (« ? » s'il est seulement probable), sinon « Boss »."""
    if code in TRAINING_DUMMIES:
        return L["combat_dummy"]
    name, sure = BOSS_NAMES.get(code, (None, False))
    return (name if sure else f"{name} ?") if name else L["combat_boss"]
BOSS_MIN_SPAN = 25.0    # boss : la cible principale encaisse tes coups pendant au moins 25 s…
BOSS_MIN_SHARE = 0.5    # … et prend au moins la moitié de tes dégâts (un pack de monstres meurt plus vite et se partage)
FIGHTS_DIR = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "fights")
# Récolte et Kinah de chaque jour, pour la page Récolte d'Aion 2 Builder : un fichier par jour de jeu (AAAA-MM-JJ.json).
GATHER_DIR = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "gathering")
GATHER_KEEP_DAYS = 60


# Marques d'un coup (enregistrement du 28/10/2026, recoupé sort par sort avec le détail de NotMeter) : dans l'octet de
# drapeaux du bloc, 0x04 = coup parfait, 0x08 = coup puissant ; dans le switch, 0x20 = coups multiples.
HIT_PERFECT, HIT_POWERFUL, HIT_MULTI = 1, 2, 4
HIT_COUNTS = ("hits", "crits", "back", "perfect", "powerful", "multi")  # ce que le tableau compte pour chaque coup


def parse_hit(p):
    """Un coup : (cible, attaquant, sort, critique, angle, échelle, dégâts, marques) ; angle 1 = de dos, 2 = de face, None =
    inconnu ; marques : HIT_PERFECT (coup parfait), HIT_POWERFUL (coup puissant), HIT_MULTI (coups multiples).
    Les enregistrements sans valeur (esquive, résistance, marque) ne comptent pas. None si le message ne se lit pas ou n'est pas un coup."""
    try:
        target, i = read_varint(p, 0)
        switch, i = read_varint(p, i)
        _, i = read_varint(p, i)
        actor, i = read_varint(p, i)
        skill = int.from_bytes(p[i:i + 4], "little")
        i += 5  # sort, puis un octet
        kind, i = read_varint(p, i)
        low = switch & 0x0F
        if low in (0, 2):  # sans valeur : esquive, résistance, ou marque sur le coup précédent - pas un coup (recoupé avec NotMeter)
            return None
        if not 4 <= low <= 7:
            return None
        skip = {5: 12, 6: 10, 7: 14}.get(low, 8)
        angle = None
        marks = HIT_MULTI if switch & 0x20 else 0
        if low & 2:  # drapeaux, PV rendus (varint), angle : la longueur du varint décale la suite
            marks |= (HIT_PERFECT if p[i] & 0x04 else 0) | (HIT_POWERFUL if p[i] & 0x08 else 0)
            j = i + 1
            _, j = read_varint(p, j)
            angle = p[j]
            skip += j - i - 2
        i += skip
        scale, i = read_varint(p, i)
        damage, i = read_varint(p, i)
        if scale == 0:  # bourrage : l'échelle et les dégâts viennent après
            scale, damage = damage, read_varint(p, i)[0]
        return target, actor, skill, kind == 3, angle, scale, damage, marks
    except (IndexError, ValueError):
        return None


def parse_cast(p):
    """Un lancer : (lanceur, sort, forme) ou None. Forme 2 : le lancer sur sa cible (cible et position suivent) ;
    0 : sa suite, 0,15 à 0,4 s après. Chaque utilisation envoie en général les deux."""
    try:
        actor, i = read_varint(p, 0)
        return actor, int.from_bytes(p[i + 1:i + 5], "little"), p[i + 6] if len(p) > i + 6 else -1
    except IndexError:
        return None


def scale_sig(scale):
    """Signature d'une échelle de puissance : ses 3 derniers chiffres. Les milliers bougent pendant le combat (11 714,
    13 714…), pas eux, et les invocations d'un joueur ont les mêmes que lui (enregistrement du 28/10/2026). None pour une
    échelle ronde (10 000 : commune à plusieurs joueurs)."""
    return scale % 1000 or None


def skill_base(code):
    """Sort sans sa variante : les 4 derniers chiffres (spécialisations) ne changent pas le sort."""
    return code // 10000 * 10000 if code >= 10_000_000 else code


def boss_attacks(hits, boss, is_player):
    """Les lancers du boss sur les joueurs : [(heure, sort, {cibles})], un lancer = ses coups d'un même sort à moins de
    AGGRO_WINDOW s (plusieurs cibles : un sort de zone). hits : [(heure, monstre, sort, cible)]."""
    out, last = [], {}
    for t, actor, skill, target in hits:
        if actor != boss or not is_player(target):
            continue
        i = last.get(skill)
        if i is not None and t - out[i][0] <= AGGRO_WINDOW:
            out[i][2].add(target)
        else:
            last[skill] = len(out)
            out.append((t, skill, {target}))
    return out


def aggro_losses(attacks, me):
    """Pertes d'aggro : lancers sur une seule cible qui ne t'ont pas visé, d'un sort qui te vise d'habitude (toi au moins la
    moitié de ses lancers sur une seule cible). Un sort de zone ou un sort qui vise au hasard est une mécanique, pas ça."""
    single = {}
    for t, skill, targets in attacks:
        if len(targets) == 1:
            on_me, n = single.get(skill, (0, 0))
            single[skill] = (on_me + (me in targets), n + 1)
    tank = {s for s, (on_me, n) in single.items() if n >= 2 and on_me >= 0.5 * n}
    return [(t, skill, next(iter(targets))) for t, skill, targets in attacks if skill in tank and len(targets) == 1 and me not in targets]


def main_target(damage, maxhp, group=None):
    """Cible principale d'un combat : parmi celles qui ont pris au moins 20 % de tes dégâts sur ta cible la plus frappée (et,
    en groupe, au moins la moitié des dégâts du groupe de la plus frappée par tous), la plus grosse (PV max lus à son
    apparition, 41 36) : le boss, pas un add que tu tapes longtemps, ni un objet du combat à plus de PV que le boss mais
    peu frappé (Talisra du Néant, 04/11). PV inconnus : la plus frappée. None sans cible."""
    if not damage:
        return None
    top = max(damage.values())
    cands = [t for t, d in damage.items() if d >= MAIN_MIN_SHARE * top]
    if group:
        took = {t: max(group.get(t, 0), damage[t]) for t in cands}
        best = max(took.values())
        cands = [t for t in cands if took[t] >= MAIN_GROUP_SHARE * best]
    return max(cands, key=lambda t: (maxhp.get(t, 0), damage[t]))


# Rappel des sorts prêts (option ⋯ → Affichage, coupée par défaut) : recharge des sorts actifs de joueur d'au moins 8 s,
# par code de sort sans variante (un lancer ajoute la variante dans ses 4 derniers chiffres : voir skill_base).
# Source : Aion 2 Builder, src/Aion2Builder.Core/GameData/Defaults/spells.json (relevé metabot.gg d'octobre 2026, sorts au
# niveau 1 sans spécialisation) : sorts « Active » à 8 chiffres dont le cooldown est d'au moins 8 s. Générée le 04/11/2026.
SKILL_COOLDOWNS = {
    11050000: ("Onde broyeuse", 20), 11100000: ("Coup féroce anéantissant", 45), 11190000: ("Frappe bondissante", 15),
    11200000: ("Entaille de chevilles", 10), 11260000: ("Dissipation de choc", 60), 11290000: ("Épée dévastatrice", 20),
    11300000: ("Contrainte aérienne", 45), 11360000: ("Coup de ruée", 20),
    12090000: ("Châtiment", 30), 12100000: ("Coup puissant au bouclier", 10), 12130000: ("Capture", 15),
    12260000: ("Dissipation de choc", 60), 12270000: ("Coup féroce fragilisant", 10), 12300000: ("Annihilation", 20),
    12350000: ("Frappe d'égide", 30), 12430000: ("Charge au bouclier", 20),
    13050000: ("Entaille éclair", 10), 13060000: ("Attaque surprise", 10), 13070000: ("Embuscade", 20),
    13130000: ("Explosion de glyphe", 10), 13210000: ("Entaille tourbillonnante", 10), 13220000: ("Chute de l'ombre", 20),
    13260000: ("Dissipation de choc", 60), 13360000: ("Infiltration", 20),
    14010000: ("Visée de flèche", 20), 14070000: ("Flèche oppressive", 20), 14080000: ("Flèche déchirante", 20),
    14090000: ("Flèche à marque", 10), 14110000: ("Flèche de tempête", 20), 14130000: ("Flèche à traquenard", 15),
    14170000: ("Piège à explosion", 20), 14260000: ("Dissipation de choc", 60),
    15060000: ("Feu de l'enfer", 45), 15110000: ("Entrave d'hiver", 45), 15150000: ("Gel", 30),
    15220000: ("Gel explosif", 10), 15240000: ("Dissipation de choc", 60), 15280000: ("Vent glacial", 15),
    15310000: ("Vœu de concentration", 60),
    16070000: ("Cri de l'âme", 45), 16100000: ("Invocation : Esprit du feu", 15),
    16110000: ("Invocation : Esprit de l'eau", 15), 16120000: ("Invocation : Esprit du vent", 15),
    16130000: ("Invocation : Esprit de la terre", 15), 16140000: ("Attaque conjointe : Malédiction", 10),
    16200000: ("Dissipation de choc", 60),
    17060000: ("Fulguration", 45), 17070000: ("Enchaînement de douleur", 20), 17080000: ("Sceau d'affaiblissement", 10),
    17090000: ("Lumière de restauration", 30), 17120000: ("Halo de récupération", 12), 17150000: ("Aura sacrée", 30),
    17240000: ("Dissipation de choc", 60),
    18060000: ("Coup percutant", 15), 18080000: ("Frappe déferlante", 20), 18090000: ("Frappe de ruée", 15),
    18120000: ("Sort de récupération", 15), 18150000: ("Frappe brûlante", 10), 18200000: ("Dissipation de choc", 60),
    18210000: ("Coup vibrant", 20), 18290000: ("Frappe tournoyante", 30),
}
READY_WAIT = 2.0       # un sort prêt depuis plus de 2 s sans être relancé est rappelé…
ITEMS_EVERY = 600.0         # objets du sac à nommer (#64) : envoyés au plus toutes les 10 min, et seulement s'ils ont changé
HEALTH_WINDOW = 120.0       # « le jeu a changé » : fenêtre d'observation du flux du jeu
HEALTH_MIN_FRAMES = 400     # … au moins autant de messages du jeu dans la fenêtre (en jeu : des milliers)
HEALTH_MIN_BYTES = 200_000  # … ou autant d'octets reçus, si plus aucun message ne se découpe
HEAL_ALLY_WINDOW = 120.0  # un joueur qui a frappé une créature depuis moins de 2 min : un allié (ses soins reçus ne sont pas des coups)
READY_HOLD = 30.0      # … jusqu'à 30 s : au-delà, il est gardé exprès (soin, dissipation, invocation déjà là)
READY_CDR = 0.9        # sans écart vu entre deux lancers : recharge de la table × 0,9 (réduction de recharge courante)
READY_SAME_USE = 1.0   # deux lancers du même sort à moins de 1 s : une seule utilisation (formes 2 et 0 de 02 38)
READY_MIN_GAP = 0.3    # un écart sous 30 % de la recharge de la table (recharge remise à zéro) ne compte pas comme recharge
READY_SHOWN = 2        # noms affichés au plus


class Fights:
    """Tes combats, pour Aion 2 Builder : tes lancers et tes coups (ceux de tes invocations compris : même échelle de
    puissance, sorts de ta classe), les coups reçus et tes soins, tant qu'ils se suivent à moins de 15 s. Chaque combat
    est écrit dans %LOCALAPPDATA%\\AION2-pet-meter\\fights. Rien n'est envoyé."""

    def __init__(self):
        self.lock = threading.Lock()
        self.enabled = True
        self.me = None        # ton entité (stats 4a 36, ou entrée dans une zone 33 36)
        self.name = ""        # ton perso (33 36, ou le dernier connu du Tracker)
        self.scale = None     # ton échelle de puissance (tes invocations ont la même)
        self.prefix = None    # 2 premiers chiffres de tes sorts (ta classe)
        self.fight = None
        self.recent_casts = []  # tes derniers lancers, pour garder ceux d'avant le premier coup
        self.emit = lambda ev: None
        self.last_path = None
        self.pinned = False   # diagnostic (--fights --me) : « toi » imposé, les stats du jeu ne le changent pas
        self.map = 0          # carte en cours (21 36)
        self.players = set()  # entités vues avec un sort de joueur (8 chiffres) : une cible joueur = combat JcJ
        self.allies = {}      # joueur → dernier coup qu'il a porté à une créature : un allié (ses soins ne sont pas des coups)
        self.all_kinds = False  # False : seuls les boss, mannequins et combats JcJ sont écrits
        self.ready_state = None  # rappel des sorts prêts : [combat, lancers déjà lus, {sort: [dernière utilisation, plus petit écart]}]

    def set_me(self, entity, name=None):
        with self.lock:
            if entity and entity != self.me and not self.pinned:
                self.flush()
                self.me, self.scale, self.prefix = entity, None, None
            if name:
                self.name = name

    def stats(self, p):
        try:
            self.set_me(read_varint(p, 0)[0])
        except IndexError:
            pass

    def best_dps(self, code):
        """Ton meilleur DPS contre cette créature dans les combats gardés de ce perso (30 au plus), None sans précédent."""
        best = None
        try:
            names = [n for n in os.listdir(FIGHTS_DIR) if n.endswith(".json")]
        except OSError:
            return None
        for n in names:
            try:
                with open(os.path.join(FIGHTS_DIR, n), encoding="utf-8") as f:
                    old = json.load(f)
                if old.get("target", {}).get("code") == code and old.get("character") == self.name and old.get("duration"):
                    dps = old["damage"] / old["duration"]
                    best = dps if best is None else max(best, dps)
            except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError):
                continue
        return round(best) if best else None

    def tick(self, now):
        with self.lock:
            if self.fight and now - self.fight["last"] > FIGHT_GAP:
                self.flush()

    def ready_skills(self, now):
        """Rappel des sorts prêts (option) : les sorts de SKILL_COOLDOWNS que tu as déjà lancés dans ce combat et qui sont
        prêts depuis plus de READY_WAIT s (et au plus READY_HOLD s) sans avoir été relancés, le dernier prêt d'abord ; None
        hors combat. Prêt = dernière utilisation + recharge effective : le plus petit écart vu dans ce combat entre deux de
        tes utilisations du sort, sinon la recharge de la table × READY_CDR. Appelé par l'overlay au plus deux fois par
        seconde, jamais par paquet : seuls les lancers arrivés depuis l'appel précédent sont relus."""
        with self.lock:
            f = self.fight
            if f is None or now - f["last"] > FIGHT_GAP:  # fini (il sera écrit au prochain message du jeu)
                self.ready_state = None
                return None
            if self.ready_state is None or self.ready_state[0] is not f:
                self.ready_state = [f, 0, {}]
            state = self.ready_state
            new = f["casts"][state[1]:]
            state[1] = len(f["casts"])
        uses = state[2]
        for t, code, _ in new:
            known = SKILL_COOLDOWNS.get(code)
            if known is None:
                continue
            use = uses.get(code)
            if use is None:
                uses[code] = [t, None]
                continue
            gap = t - use[0]
            if gap < READY_SAME_USE:  # la suite de la même utilisation
                continue
            if gap >= READY_MIN_GAP * known[1]:
                use[1] = gap if use[1] is None else min(use[1], gap)
            use[0] = t
        ready = []
        for code, (last, gap) in uses.items():
            since = now - last - (gap or SKILL_COOLDOWNS[code][1] * READY_CDR)
            if READY_WAIT < since <= READY_HOLD:
                ready.append((since, code))
        return [code for _, code in sorted(ready)]

    def mine(self, actor, skill, scale, mobs):
        """Coup à toi : le tien, ou celui d'une de tes invocations : une créature (apparue en 41 36) rattachée à toi par son
        apparition, sinon de même échelle de puissance que toi avec un sort de ta classe. Jamais un joueur : un autre joueur
        de ta classe peut avoir la même échelle que toi (une valeur ronde comme 10 000), ses coups ouvraient alors un combat
        « à toi » sur sa cible."""
        if actor == self.me:
            return True
        owner = LIVE.owners.get(actor)
        if owner is not None:
            return owner in ("me", self.me)
        return (actor in mobs and actor not in LIVE.names and self.scale is not None and scale == self.scale
                and self.prefix is not None and skill >= 10_000_000 and skill // 1_000_000 == self.prefix)

    def heal(self, actor, target, skill, mobs, now):
        """Un « coup » de joueur sur un autre joueur allié est un soin (Clerc, Aède…) : le jeu l'envoie comme un coup, avec
        la valeur soignée. Allié : un joueur (jamais une créature) qui a frappé une créature depuis moins de 2 min ; un
        adversaire en JcJ, lui, frappe des joueurs. Avant, la cible principale d'un soigneur pouvait devenir l'allié soigné, et
        le combat s'écrivait en JcJ ; les soins d'un Clerc du groupe comptaient aussi dans ses dégâts."""
        return (skill >= 10_000_000 and target != actor and target not in mobs and target in self.players
                and now - self.allies.get(target, -1e9) < HEAL_ALLY_WINDOW)

    def seen(self, actor, skill):
        """Un sort de joueur (8 chiffres) : l'entité est un joueur."""
        if skill >= 10_000_000:
            if len(self.players) > 5000:
                self.players.clear()
            self.players.add(actor)

    def cast(self, p, now=None):
        r = parse_cast(p)
        if r:
            self.seen(r[0], r[1])
            LIVE.cast(r[0], r[1], self.me, r[2], now)
            if self.me is not None and r[0] == self.me:
                AURAS.cast(skill_base(r[1]), time.time() if now is None else now)
        if not r or not self.enabled or self.me is None or r[0] != self.me:
            return
        now = time.time() if now is None else now
        with self.lock:
            code = skill_base(r[1])
            if self.fight:
                self.fight["casts"].append((now, code, r[2]))
                self.fight["last"] = max(self.fight["last"], now)
            else:
                self.recent_casts = [c for c in self.recent_casts if now - c[0] < 5] + [(now, code, r[2])]

    def hit(self, p, mobs, now=None):
        h = parse_hit(p)
        if not h or self.me is None:
            return
        target, actor, skill, crit, angle, scale, damage, marks = h
        now = time.time() if now is None else now
        self.seen(actor, skill)
        if target in mobs and actor in self.players:
            if len(self.allies) > 5000:
                self.allies.clear()
            self.allies[actor] = now
        if self.heal(actor, target, skill, mobs, now):
            # Un soin, pas un coup : ni dégâts, ni cible, ni ligne au compteur ; gardé à part dans le combat en cours.
            if self.enabled and damage > 0:
                with self.lock:
                    f = self.fight
                    if f is not None and self.mine(actor, skill, scale, mobs):
                        f.setdefault("given", []).append((now, damage))
                    elif f is not None and target == self.me:
                        f["heals"].append((now, damage))
            return
        # Compteur de dégâts en direct : tous les joueurs, même si l'écriture des combats est coupée.
        LIVE.hit(target, actor, skill, crit, scale, damage, now, actor != target and self.mine(actor, skill, scale, mobs), mobs, self.me, angle, marks)
        if not self.enabled:
            return
        with self.lock:
            if actor == self.me and 1_000 <= scale <= 200_000:
                self.scale = scale
            if actor == self.me and skill >= 10_000_000:
                self.prefix = skill // 1_000_000
            f = self.fight
            if f is not None and actor != target and actor in mobs and skill < 10_000_000:
                mob_hits = f.setdefault("mobhits", [])
                if len(mob_hits) < BOSS_HITS_MAX:  # qui le boss frappe : aggro, pour le Builder
                    mob_hits.append((now, actor, skill, target, damage))
            if actor != target and self.mine(actor, skill, scale, mobs):
                if f is None:
                    f = self.fight = {"first": now, "last": now, "hits": [], "taken": [], "heals": [], "casts": list(self.recent_casts),
                                      "targets": {}, "codes": {}, "spans": {}, "map": self.map}
                    self.recent_casts = []
                f["last"] = now
                # Chaque coup avec son heure et sa cible : le combat écrit sera celui de la cible principale (le boss).
                f["hits"].append((now, target, skill_base(skill), damage, crit, angle, actor != self.me))
                f["targets"][target] = f["targets"].get(target, 0) + damage
                span = f["spans"].setdefault(target, [now, now])  # premier et dernier coup sur cette cible
                span[1] = now
                if target not in f["codes"] and target in mobs:  # code de la créature, gardé : sa mort l'efface des apparitions
                    f["codes"][target] = mobs[target]
                if len(f["targets"]) >= FIGHT_MAX_TARGETS:  # un farm sans pause de 15 s : clos (il grossissait sans fin)
                    self.flush()
            elif f is not None and target == self.me and actor != self.me:
                # Un sort de joueur (8 chiffres) d'un autre que toi qui n'est pas ta cible : le soin d'un allié ou de son
                # invocation (groupe du 28/10/2026 : Lumière de soin, Halo de récupération, Pouvoir de la vie, Sort de
                # récupération…), pas un coup ; il était compté dans les dégâts reçus.
                f["heals" if skill >= 10_000_000 and actor not in f["targets"] else "taken"].append((now, damage))
            elif f is not None and actor == target == self.me and damage > 1:
                f["heals"].append((now, damage))

    def aggro_rows(self, f, boss, first, last):
        """Coups du boss pendant le combat (sous verrou) : qui il a frappé (« me », un nom, « Classe n » ou None pour une
        créature), avec quel sort : la carte « Aggro du boss » d'Aion 2 Builder."""
        rows = [(t, s, tg, d) for t, a, s, tg, d in f.get("mobhits", []) if a == boss and first - 2 <= t <= last + 2]
        who = LIVE.labels({tg for _, _, tg, _ in rows}, self.me)
        return [{"t": round(t - first, 2), "skill": s, "to": who[tg][0], "player": who[tg][1], "damage": d} for t, s, tg, d in rows]

    def died(self, entity):
        """Mort de ta cible principale : le combat est écrit tout de suite, sans attendre 15 s ni y mêler le pack suivant."""
        with self.lock:
            if self.fight and entity == main_target(self.fight["targets"], LIVE.maxhp, LIVE.group_damage()):
                self.flush()

    def kind(self, f, main, total):
        """Mannequin (code connu), JcJ (la cible lance des sorts de joueur), boss (cible principale frappée pendant au moins
        25 s et qui prend au moins la moitié de tes dégâts) ou « other » : un pack de monstres, un monstre achevé."""
        target, damage = main
        code = f["codes"].get(target, 0)
        first, last = f["spans"].get(target, (0, 0))
        if code in TRAINING_DUMMIES:
            return "dummy"
        if target in self.players:
            return "pvp"
        if code and last - first >= BOSS_MIN_SPAN and damage >= BOSS_MIN_SHARE * total:
            return "boss"
        return "other"

    def flush(self):
        """Écrit le combat en cours (appelé sous verrou) s'il en est un : boss, mannequin ou JcJ (tous si all_kinds).
        Boss, mannequin et JcJ : ce qui est écrit, c'est la cible principale, de ton premier à ton dernier coup sur elle
        (les monstres d'avant et les adds ne comptent pas), avec tes dégâts seconde par seconde ; le combat entier en rappel."""
        f, self.fight = self.fight, None
        if not f or len(f["hits"]) < FIGHT_MIN_HITS or f["last"] - f["first"] < FIGHT_MIN_SECONDS:
            return
        total = sum(h[3] for h in f["hits"])
        target = main_target(f["targets"], LIVE.maxhp, LIVE.group_damage())
        main = (target, f["targets"][target]) if target is not None else (0, 0)
        kind = self.kind(f, main, total)
        if kind == "other" and not self.all_kinds:  # un pack de monstres : rien à écrire, ni combat ni journal
            return
        hits = f["hits"] if kind == "other" else [h for h in f["hits"] if h[1] == main[0]]
        first, last = (f["first"], f["last"]) if kind == "other" else (hits[0][0], hits[-1][0])
        duration = max(1.0, last - first)
        skills = {}
        for t, _, code, damage, crit, angle, summon in hits:
            s = skills.setdefault(code, {"hits": 0, "damage": 0, "crits": 0, "back": 0, "front": 0, "positioned": 0, "max": 0, "summon": summon})
            s["hits"] += 1
            s["damage"] += damage
            s["crits"] += crit
            s["max"] = max(s["max"], damage)
            if angle in (0, 1, 2):
                s["positioned"] += 1
                s["back"] += angle == 1
                s["front"] += angle == 2
        casts = [c for c in f["casts"] if first - 2.0 <= c[0] <= last + 0.5]
        taken = [d for t, d in f["taken"] if first <= t <= last]
        heals = [d for t, d in f["heals"] if first <= t <= last]
        given = [d for t, d in f.get("given", []) if first <= t <= last]
        timeline = [0] * (int(last - first) + 1)
        for h in hits:
            timeline[int(h[0] - first)] += h[3]
        # Dégâts reçus et soins seconde par seconde, alignés sur timeline (même premier instant, une case par seconde) :
        # Aion 2 Builder les met face à tes dégâts.
        taken_timeline, heals_timeline = [0] * len(timeline), [0] * len(timeline)
        for seconds, rows in ((taken_timeline, f["taken"]), (heals_timeline, f["heals"])):
            for t, d in rows:
                if first <= t <= last:
                    seconds[int(t - first)] += d
        damage = sum(h[3] for h in hits)
        fight = {
            "version": 3, "kind": kind, "meter": f"Pet Meter {VERSION}", "character": self.name, "entity": self.me,
            "start": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(first)),
            "startUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(first)),
            "duration": round(duration, 1), "damage": damage, "hits": len(hits),
            "target": {"entity": main[0], "code": f["codes"].get(main[0], 0), "damage": main[1]},
            "skills": [dict(code=c, **s) for c, s in sorted(skills.items(), key=lambda kv: -kv[1]["damage"])],
            "casts": [[round(t - first, 2), c, form] for t, c, form in casts],
            "taken": {"damage": sum(taken), "hits": len(taken), "max": max(taken, default=0)},
            "heals": {"amount": sum(heals), "hits": len(heals)}, "map": f.get("map", self.map),
            "healsGiven": {"amount": sum(given), "hits": len(given)},
            "timeline": timeline, "takenTimeline": taken_timeline, "healsTimeline": heals_timeline,
            "aggro": self.aggro_rows(f, main[0], first, last),
            "whole": {"duration": round(max(1.0, f["last"] - f["first"]), 1), "damage": total, "offset": round(first - f["first"], 1)},
        }
        # Les joueurs du combat (toi compris) vus par le compteur en direct sur la cible principale : nom, classe,
        # puissance, DPS, part, sorts principaux. Champ facultatif : absent si le compteur n'a pas ce combat.
        group = LIVE.roster(main[0], self.name) if main[0] else None
        if group and group["players"]:
            fight["version"] = 4
            fight["players"] = group["players"]
            fight["group"] = {"duration": group["duration"], "damage": group["damage"]}
        # Ton meilleur DPS sur ce boss parmi les combats gardés (avant celui-ci), pour le message de fin.
        best = self.best_dps(fight["target"]["code"]) if kind in ("boss", "dummy") and fight["target"]["code"] else None
        try:
            os.makedirs(FIGHTS_DIR, exist_ok=True)
            name = "".join(ch for ch in self.name if ch.isalnum()) or "perso"
            path = os.path.join(FIGHTS_DIR, time.strftime("%Y%m%d-%H%M%S", time.localtime(first)) + f"-{name}.json")
            with open(path, "w", encoding="utf-8") as out:
                json.dump(fight, out, ensure_ascii=False)
            self.last_path = path
            for old in sorted(os.listdir(FIGHTS_DIR), reverse=True)[FIGHTS_KEEP:]:  # les plus anciens au-delà de 30
                if old.endswith(".json"):
                    os.remove(os.path.join(FIGHTS_DIR, old))
            log("combat :", kind, path, f"{duration:.0f} s", damage, "dégâts")
            self.emit(("fight", round(duration), round(damage / duration), best))
        except OSError as e:
            log("combat non écrit :", e)


FIGHTS = Fights()


def parse_stat_list(p, i):
    """<n varint> puis n × (<id u16> <valeur i32 signée>) à partir de p[i], suivis de 8 octets : {id: valeur} ; None si la
    longueur ne colle pas (autre format : rien n'est pris)."""
    n, i = read_varint(p, i)
    end = i + 6 * n
    if end + 8 != len(p):
        return None
    return {int.from_bytes(p[j:j + 2], "little"): int.from_bytes(p[j + 2:j + 6], "little", signed=True) for j in range(i, end, 6)}


class SelfSheet:
    """Tes stats telles que le jeu les envoie : la fiche complète à la connexion et après une téléportation (49 36), puis
    ce qui change (4a 36, à chaque buff en combat). Notées hors combat seulement, pour ne pas garder un buff passager.
    Gardées par perso dans %LOCALAPPDATA%/AION2-pet-meter/ingame-stats.json, identifiants bruts du jeu : Aion 2 Builder
    y reprend, sur ton clic, PV, PM, VIT… dans « Stats en jeu ». Écrit au plus toutes les 10 s, seulement si ça a changé ;
    rien d'envoyé."""
    PATH = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "ingame-stats.json")
    EVERY = 10.0

    def __init__(self):
        self.name = None      # ton perso (entrée dans une zone, 33 36)
        self.values = None    # {id: valeur} depuis la dernière fiche complète
        self.dirty = False
        self.saved_at = 0.0

    def sheet(self, p):
        if len(p) < 3:
            return
        values = parse_stat_list(p, 2)
        if values:
            self.values, self.dirty = values, True

    def delta(self, p):
        if self.values is None:
            return
        values = parse_stat_list(p, read_varint(p, 0)[1])
        if values:
            self.values.update(values)
            self.dirty = True

    def tick(self, now):
        if not self.dirty or not self.name or now - self.saved_at < self.EVERY or FIGHTS.fight:
            return
        self.dirty, self.saved_at = False, now
        try:
            with open(self.PATH, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        chars = data.get("chars") if isinstance(data.get("chars"), dict) else {}
        chars[self.name] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "version": VERSION,
                            "stats": {str(k): v for k, v in sorted(self.values.items())}}
        try:
            os.makedirs(os.path.dirname(self.PATH), exist_ok=True)
            tmp = self.PATH + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"chars": chars}, f, ensure_ascii=False)
            os.replace(tmp, self.PATH)
        except OSError as e:
            log_rare("sheet", "fiche de stats non écrite :", e)


SELF_SHEET = SelfSheet()


# ---------------------------------------------------------------- inventaire (lecture seule)
# Décodé le 04/11/2026 sur deux connexions (218 et 222 objets lus octet par octet, vérifié en Perl ; voir docs/PROTOCOL.md).
OP_INVENTORY = b"\x11\x56"  # ton inventaire complet, une fois à l'entrée en jeu (avant 33 36)
INV_EQUIPPED = 11           # conteneur des pièces portées (emplacement = slotPos du site officiel)
INV_TRANSIENT = 4           # conteneur de passage (âmes de familier) : pas gardé
INV_BAG = 1                 # sac (cube) : butin, récolte, Kinah
# Le coffre (2 et 15) arrive en entier dans 11 56 à l'entrée en jeu ; l'ouvrir n'envoie rien ; ses dépôts passent par
# 1b 56 (et un résumé 43 56, pas lu) : vu le 04/11/2026.
INV_NAMES = {INV_BAG: "sac", 2: "coffre", 15: "coffre", INV_EQUIPPED: "porté", 14: "arcanes rangées", 18: "rangement"}


class ItemReader:
    """Objets de 11 56 et 1b 56. Les champs se suivent octet par octet, sauf les booléens : rangés 8 par octet, bit 0
    d'abord ; un nouvel octet est pris dans le flux, là où l'on en est, quand on lit un booléen alors que l'octet en cours
    est plein, et il sert ensuite aux objets suivants (d'où des objets de 35 ou 36 octets)."""

    def __init__(self, p, i=0):
        self.p, self.i = p, i
        self.bits, self.used = 0, 8

    def take(self, n):
        if n < 0 or self.i + n > len(self.p):
            raise ValueError("message trop court")
        b = self.p[self.i:self.i + n]
        self.i += n
        return b

    def u8(self):
        return self.take(1)[0]

    def uint(self, n):
        return int.from_bytes(self.take(n), "little")

    def i32(self):
        return int.from_bytes(self.take(4), "little", signed=True)

    def flag(self):
        if self.used == 8:
            self.bits, self.used = self.u8(), 0
        v = (self.bits >> self.used) & 1
        self.used += 1
        return bool(v)

    def varint(self):
        v = s = 0
        while True:
            c = self.u8()
            v |= (c & 0x7F) << s
            s += 7
            if not c & 0x80:
                return v

    def stat_list(self):
        out = {}
        for _ in range(self.u8()):
            sid = self.uint(2)
            out[sid] = self.i32()
        return out

    def skill_list(self):
        out = []
        for _ in range(self.u8()):
            skill = self.uint(4)
            out.append((skill, self.u8()))
        return out

    def item(self):
        it = {"equip": self.u8() == 1, "uid": self.take(8).hex(), "item": self.uint(4), "qty": self.uint(8),
              "cont": self.u8(), "slot": self.uint(4)}
        self.flag()                                  # inconnu (toujours faux)
        self.take(self.u8())                         # nom du fabricant (armes fabriquées) : pas gardé
        it["expires"] = self.uint(8)                 # fin de validité, ms UTC ; 0 = jamais
        self.flag()                                  # inconnu
        if it["equip"]:
            d = it["equip"] = {"enchant": self.uint(4)}
            self.take(10)                            # inconnu
            d["score"] = self.uint(4)                # niveau de la pièce + enchantement + grades des pierres
            self.flag()                              # inconnu
            self.u8()                                # emplacement porté (= slot si cont == 11)
            stones = []
            for _ in range(self.u8()):               # une entrée par alvéole ; (0, 0, 0) = vide
                stone = self.uint(4)
                sid = self.uint(2)
                stones.append((stone, sid, self.u8()))
            d["stones"] = [s for s in stones if s[0]]
            self.take(9)                             # lien : 01, perso u32, 00, serveur u16, u8 (pas gardé)
            gods = [self.uint(4) for _ in range(self.u8())]
            d["god_stones"] = [g for g in gods if g]
            if self.u8():                            # arcane : stat divine principale
                sid = self.uint(2)
                d["arcana"] = (sid, self.i32())
            d["opts"] = self.stat_list()             # options aléatoires, mêmes ids que 49 36 (% × 100)
            self.stat_list()                         # deuxième liste, toujours à 0
            d["skills"] = self.skill_list()          # (compétence, +niveau)
            self.skill_list()                        # deuxième liste, niveaux à 0
            self.take(3)                             # inconnu
        return it


def parse_inventory(p):
    """11 56 : u16 | varint n | n objets | 6 octets. Liste d'objets ; ValueError si illisible."""
    r = ItemReader(p)
    r.take(2)
    return [r.item() for _ in range(r.varint())]


def parse_item_changes(p):
    """1b 56 : varint n | n × (opération u8 : 0 nouvelle pile, 1 nouvelle quantité, 2 pile retirée | objet | raison 3 octets)."""
    r = ItemReader(p)
    out = []
    for _ in range(r.varint()):
        op = r.u8()
        it = r.item()
        it["op"], it["reason"] = op, r.take(3).hex()
        out.append(it)
    return out


class Inventory:
    """Ton inventaire, en lecture seule : la liste complète à l'entrée en jeu, puis chaque changement. Gardé par perso
    dans %LOCALAPPDATA%/AION2-pet-meter/inventory.json pour Aion 2 Builder (ressources, pièces portées et leurs options) ;
    écrit hors combat, au plus toutes les 10 s, seulement si ça a changé ; rien d'envoyé. L'identifiant d'exemplaire (uid)
    ne vaut que pour la connexion : il n'est pas écrit."""
    PATH = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "inventory.json")
    EVERY = 10.0

    def unnamed(self):
        """Objets du sac et du coffre que le Pet Meter ne sait pas nommer (ni ressource de récolte, ni Kinah, ni pièce portée) :
        numéro, quantité, conteneur et case, pour qu'un joueur d'Aion 2 Todo leur donne leur nom une fois pour tous (prix HdV,
        proposition #64). Rien d'autre : ni l'identifiant d'exemplaire, ni les options."""
        try:
            items = list((self.items or {}).values())
        except RuntimeError:  # changé pendant la lecture : la prochaine synchro l'enverra
            return []
        out = {}
        for it in items:
            if it.get("cont") not in (INV_BAG, 2, 15) or it["item"] == KINA_NUM or it["item"] in GATHER_ITEMS or it.get("equip"):
                continue
            row = out.setdefault(it["item"], {"id": it["item"], "qty": 0, "cont": it["cont"], "slot": it.get("slot", 0)})
            row["qty"] += it.get("qty", 0)
        return sorted(out.values(), key=lambda r: -r["qty"])[:300]

    def __init__(self):
        self.items = None    # {uid: objet} depuis la dernière liste complète
        self.name = None
        self.dirty = False
        self.saved_at = 0.0

    def full(self, p):
        self.items = {it["uid"]: it for it in parse_inventory(p) if it["cont"] != INV_TRANSIENT}
        self.dirty = True

    def changes(self, changes):
        if self.items is None:
            return
        for it in changes:
            if it["cont"] == INV_TRANSIENT:
                continue
            if it["op"] == 2 or it["qty"] == 0:
                self.items.pop(it["uid"], None)
            else:
                self.items[it["uid"]] = it
            self.dirty = True

    @staticmethod
    def row(it):
        row = {"item": it["item"], "qty": it["qty"], "cont": it["cont"], "slot": it["slot"]}
        if it["expires"]:
            row["expires"] = it["expires"]
        if isinstance(it["equip"], dict):
            row["equip"] = {k: ({str(s): v for s, v in val.items()} if k == "opts" else val)
                            for k, val in it["equip"].items() if val or k in ("enchant", "score")}
        return row

    def tick(self, now):
        if not self.dirty or not self.name or self.items is None or now - self.saved_at < self.EVERY or FIGHTS.fight:
            return
        self.dirty, self.saved_at = False, now
        try:
            with open(self.PATH, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        chars = data.get("chars") if isinstance(data.get("chars"), dict) else {}
        rows = sorted((self.row(it) for it in self.items.values()), key=lambda r: (r["cont"], r["slot"], r["item"]))
        chars[self.name] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "version": VERSION, "items": rows}
        try:
            os.makedirs(os.path.dirname(self.PATH), exist_ok=True)
            tmp = self.PATH + ".part"
            with open(tmp, "w", encoding="utf-8") as f:  # légende des conteneurs en tête : le Builder ne code pas les numéros en dur
                json.dump({"conts": {str(c): n for c, n in INV_NAMES.items()}, "chars": chars}, f, ensure_ascii=False)
            os.replace(tmp, self.PATH)
        except OSError as e:
            log_rare("inv-write", "inventaire non écrit :", e)


INVENTORY = Inventory()


# Âmes de familier par carte, pour Aion 2 Builder (où farmer quel familier) : un fichier par jour de jeu (AAAA-MM-JJ.json).
SOULS_DIR = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "souls")
SOULS_KEEP_DAYS = 60
FARM_GAP = 60.0  # temps de farm d'une carte : l'écart entre deux de tes monstres y compte s'il fait au plus 60 s (sinon : une pause)


class SoulLog:
    """Âmes de familier gagnées par carte (21 36) et par familier, par jour de jeu (reset à 07:00 UTC), avec les monstres
    et le temps passé à farmer chaque carte : %LOCALAPPDATA%\\AION2-pet-meter\\souls\\AAAA-MM-JJ.json, gardés
    SOULS_KEEP_DAYS jours, pour Aion 2 Builder (format dans docs/PROTOCOL.md). Rempli par l'overlay (âmes 0d 90, cristaux
    11 90), écrit hors combat de boss au plus toutes les 10 s et seulement si ça a changé ; le fichier du jour est repris s'il
    existe (Pet Meter relancé dans la journée). Rien d'envoyé."""
    EVERY = 10.0

    def __init__(self):
        self.days = {}        # jour -> {carte: {"seconds", "kills", "souls": {familier: âmes}, "crystals": {familier: cristaux}}}
        self.dirty = set()    # jours à écrire
        self.saved_at = 0.0
        self.last = None      # (carte, heure) de ton dernier monstre : temps de farm
        self.cleaned = False  # jours trop anciens retirés (une fois par session)

    def maps(self, day):
        """Cartes du jour (sous la main de l'overlay), reprises du fichier du jour s'il existe."""
        maps = self.days.get(day)
        if maps is None:
            try:
                with open(os.path.join(SOULS_DIR, f"{day}.json"), encoding="utf-8") as f:
                    maps = json.load(f).get("maps")
            except (OSError, ValueError, AttributeError):
                maps = None
            if not isinstance(maps, dict) or not all(isinstance(m, dict) for m in maps.values()):
                maps = {}
            self.days[day] = maps
        return maps

    def kill(self, pet, souls=0, crystals=0, now=None):
        """Un monstre à toi sur la carte en cours : ses âmes (0d 90) ou, familier au max, ses cristaux ; pet = numéro du
        familier (None : cristaux dont le monstre n'a pas été retrouvé, seul le monstre compte)."""
        try:
            now = time.time() if now is None else now
            where, day = str(FIGHTS.map), game_day(now)
            m = self.maps(day).setdefault(where, {"seconds": 0, "kills": 0, "souls": {}})
            if self.last is not None and self.last[0] == where and 0 <= now - self.last[1] <= FARM_GAP:
                m["seconds"] = round(m.get("seconds", 0) + now - self.last[1], 1)
            self.last = (where, now)
            m["kills"] = m.get("kills", 0) + 1
            for field, n in (("souls", souls), ("crystals", crystals)):
                if n > 0 and pet is not None:
                    per = m.setdefault(field, {})
                    per[str(pet)] = per.get(str(pet), 0) + n
            self.dirty.add(day)
        except Exception as e:  # un fichier du jour abîmé ne doit pas arrêter l'overlay
            log_rare("souls-add", "âmes par carte :", repr(e))

    def tick(self, now, force=False):
        """Écrit les jours qui ont changé, au plus toutes les EVERY s (force : en quittant), hors combat : pas pendant que le
        tableau de combat est affiché (boss, mannequin, groupe). Pas « tant qu'un combat est compté » : un farm sans pause
        de 15 s en est un seul, qui ne finit jamais, et rien n'aurait été écrit de tout le farm."""
        if not self.dirty or (not force and (now - self.saved_at < self.EVERY or LIVE.showing(now))):
            return
        self.saved_at = now
        try:
            os.makedirs(SOULS_DIR, exist_ok=True)
            for day in sorted(self.dirty):
                path = os.path.join(SOULS_DIR, f"{day}.json")
                with open(path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump({"day": day, "client": f"pet-meter {VERSION}", "maps": self.days[day]}, f, ensure_ascii=False, indent=1)
                os.replace(path + ".tmp", path)
            self.dirty.clear()
            today = game_day(now)
            for day in [d for d in self.days if d != today]:  # un jour fini est écrit : plus besoin de le garder en mémoire
                del self.days[day]
            if not self.cleaned:
                self.cleaned = True
                limit = time.strftime("%Y-%m-%d", time.gmtime(now - SOULS_KEEP_DAYS * 86400))
                for name in os.listdir(SOULS_DIR):
                    if name.endswith(".json") and name[:10] < limit:
                        try:
                            os.remove(os.path.join(SOULS_DIR, name))
                        except OSError:
                            pass
        except OSError as e:
            log_rare("souls", "âmes par carte non écrites :", e)


SOULS = SoulLog()


# ---------------------------------------------------------------- où farmer (le familier suivant, quand celui en cours est au max)

PET_FARM_URL = SYNC_URL.rsplit("/api/", 1)[0] + "/api/content/pet-farm"  # base publique : monstres et zones de chaque familier
PET_FARM_FILE = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "pet-farm.json")
PACE_GAP = 300.0  # rythme d'un familier : ses âmes se suivent tant qu'il s'écoule au plus 5 min entre deux (sinon : une pause)


def fold_name(s):
    """Nom sans accents ni majuscules, pour retrouver un familier dans la base par son nom français."""
    import unicodedata
    s = "".join(c for c in unicodedata.normalize("NFD", (s or "").replace("’", "'")) if unicodedata.category(c) != "Mn").lower()
    return " ".join(s.replace("œ", "oe").replace("æ", "ae").replace(":", " ").split())


class PetFarm:
    """Où se farme chaque familier (zone, carte, niveau du monstre), pour proposer le suivant quand celui en cours est au max.
    Base publique d'Aion 2 Todo (relevée sur MetaBot.GG), lue une fois par jour au plus et seulement quand elle sert, dans un
    fil à part ; gardée dans %LOCALAPPDATA%\\AION2-pet-meter\\pet-farm.json. Rien d'envoyé, rien de lu de plus dans le jeu."""

    def __init__(self):
        self.spots = None  # nom français plié -> [(zone, carte, niveau du monstre)]
        self.maps = {}     # carte -> race (1 Élyséens, 2 Asmodiens) ; une carte absente (Reshanta) est aux deux
        self.asked = False
        self.lock = threading.Lock()

    def ensure(self, on_ready=None):
        """Lance la lecture au premier besoin (fichier du jour, sinon le site) ; on_ready est appelé quand elle est prête."""
        with self.lock:
            if self.asked:
                return
            self.asked = True
        threading.Thread(target=self._load, args=(on_ready,), daemon=True).start()

    def _load(self, on_ready):
        raw = None
        try:
            if time.time() - os.path.getmtime(PET_FARM_FILE) < 86400:
                with open(PET_FARM_FILE, encoding="utf-8") as f:
                    raw = f.read()
        except OSError:
            pass
        if raw is None:
            import urllib.request
            try:
                req = urllib.request.Request(PET_FARM_URL, headers={"User-Agent": f"AION2-pet-meter/{VERSION}"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read().decode("utf-8")
                os.makedirs(os.path.dirname(PET_FARM_FILE), exist_ok=True)
                with open(PET_FARM_FILE, "w", encoding="utf-8") as f:
                    f.write(raw)
            except Exception as e:
                log_rare("pet-farm", "base « où farmer » :", repr(e))
                try:
                    with open(PET_FARM_FILE, encoding="utf-8") as f:  # une ancienne copie vaut mieux que rien
                        raw = f.read()
                except OSError:
                    return
        self.read(raw)
        if self.spots and on_ready:
            on_ready()

    def read(self, raw):
        try:
            spots, base = {}, json.loads(raw)
            self.maps = {str(k): int(v) for k, v in (base.get("maps") or {}).items()}
            for pet in base.get("pets", []):
                here = [(f.get("z") or "", f.get("p") or "", int(f.get("l") or 0)) for f in pet.get("f", []) if f.get("z")]
                if here:
                    spots[fold_name(pet.get("n"))] = here
            self.spots = spots
        except Exception as e:
            log_rare("pet-farm-read", "base « où farmer » illisible :", repr(e))

    def next_after(self, tr, hero):
        """Le familier à farmer après celui-ci : pas encore au niveau 3, pas masqué, dans la même zone si possible (le plus
        proche de son niveau suivant), sinon sur la même carte, au monstre de niveau le plus proche. Seulement les cartes de
        ta faction : presque chaque familier a une zone jumelle chez l'autre, et le premier chiffre du numéro de serveur du
        perso dit la race (1 Élyséens, 2 Asmodiens). Renvoie (numéro, zone), zone à None pour « même zone » ; None sans base
        ou si rien ne convient."""
        if not self.spots:
            return None
        fr = tr.shared.get("fr", {})
        try:
            race = int(tr.servers.get(tr.char) or 0) // 1000
        except (TypeError, ValueError):
            race = 0

        def here(name):
            return [x for x in self.spots.get(fold_name(name), ()) if race not in (1, 2) or self.maps.get(x[1], 0) in (0, race)]
        mine = here(fr.get(hero))
        if not mine:
            return None
        zones, maps = {(z, m) for z, m, _ in mine}, {m for _, m, _ in mine}
        level = min(l for _, _, l in mine)
        same, near = [], []
        for pid, name in fr.items():
            if pid == hero or tr.levels.get(pid, 0) >= MAX_LEVEL or pid in tr.hidden:
                continue
            _, pts, need, _ = tr.view(pid)
            for z, m, l in here(name):
                if (z, m) in zones:
                    same.append((need - pts, pid, None))
                elif m in maps:
                    near.append((abs(l - level), need - pts, pid, z))
        if same:
            return min(same, key=lambda x: x[:2])[1:]
        if near:
            return min(near, key=lambda x: x[:3])[2:]
        return None


PET_FARM = PetFarm()

LIVE_BOSS_SPAN = 8.0      # vue Combat : ta cible principale frappée depuis 8 s (un monstre de farm meurt avant)
STALE_SECONDS = 10.0     # vue Combat : un joueur sans coup sur la cible depuis 10 s passe en gris (sorti de portée, mort…)
HISTORY_KEEP = 50        # combats gardés dans l'historique (fenêtre Historique, fichier combat_history.json)
SKILLS_FILE = os.path.join(RES_DIR, "data", "skills.json")  # noms, icônes des sorts et classe par préfixe (armurerie officielle)
SKILL_ICON_URL = "https://assets.playnccdn.com/static-aion2-gamedata/resources/{}.png"  # icônes officielles des sorts
# Emblèmes officiels des classes (site du jeu, page « About »), dans l'ordre du jeu : 1 Gladiateur (préfixe de sorts 11) … 8 Aède (18).
CLASS_EMBLEM_URL = "https://assets.playnccdn.com/static-about-game/aion2-global/1.0.0/img/classes/emblem-{}.webp"
# Réglages du tableau de combat (menu ⋯ → Combat), calqués sur ceux de NotMeter : colonnes affichées, formats, couleurs
# des barres par classe, lignes, largeur et hauteur, temps gardé après le combat (0 = jusqu'au prochain combat).
COMBAT_DEFAULTS = {"damage": False, "dps": True, "share": True, "dps_full": True, "damage_short": True, "class_colors": True, "class_icons": True,
                   "power": True, "share_basis": "group", "rows": 7, "width": 330, "row_h": 22, "keep": 30, "raid": False,
                   "colors": {"damage": "#FFE566", "dps": "#FFFFFF", "share": "#FFE566", "time": "#AAFAFF", "power": "#66E9FF"}}
RAID_ROWS, RAID_ROW_H = 24, 14  # mode raid compact (option ⋯ → Combat, coupée) : joueurs affichés au plus, hauteur d'une ligne
COMBAT_LAYOUT = 3  # version des réglages du tableau : 2 (v0.8.3) plus compact, tailles reprises de NotMeter remplacées ;
                   # 3 (v0.8.9) base de la contribution (part du groupe ou % des PV du boss), reprise de NotMeter
# Couleur des barres par classe (2 premiers chiffres des sorts).
CLASS_COLORS = {11: "#D9A066", 12: "#7FB2E5", 13: "#B48CE0", 14: "#7CC48A", 15: "#E07A7A", 16: "#5FC9C2", 17: "#E6D27A", 18: "#E596C8", 19: "#E8915A"}  # 19 : Pugiliste (saison 2)
NOTMETER_SETTINGS = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Not4You-Meter", "settings.json")


def notmeter_combat_settings():
    """Réglages du tableau de NotMeter (son settings.json, en clair, sur ce PC) traduits pour la vue Combat ; None s'il
    n'est pas installé. Seul ce qui existe ici est repris : colonnes, formats, couleurs, puissance de combat, lignes
    visibles, remise à zéro après le combat. Pas la largeur ni la hauteur des lignes : le tableau du Pet Meter est plus
    compact (police plus petite), les mêmes nombres le rendaient trop grand. La contribution en « % des PV du boss »
    (ContributionBasis = BossMaxHp) est reprise : PV max lus à l'apparition du boss."""
    try:
        m = json.load(open(NOTMETER_SETTINGS, encoding="utf-8-sig")).get("Meter", {})
    except Exception:
        return None
    clamp = lambda v, lo, hi, default: max(lo, min(hi, int(v))) if isinstance(v, (int, float)) else default
    hex_color = lambda v, default: v if isinstance(v, str) and len(v) == 7 and v.startswith("#") else default
    colors = COMBAT_DEFAULTS["colors"]
    return {
        "damage": bool(m.get("ShowTotalDamage", False)), "dps": bool(m.get("ShowDps", True)), "share": bool(m.get("ShowContribution", True)),
        "dps_full": m.get("DpsDisplayMode", "Full") == "Full", "damage_short": m.get("TotalDamageDisplayMode", "Short") == "Short",
        "class_colors": bool(m.get("UseJobClassColor", True)), "power": bool(m.get("ShowCombatPower", True)),
        "rows": clamp(m.get("FixedCombatRowsViewportRows"), 3, 12, 7) if m.get("FixedCombatRowsViewportEnabled") else 10,
        "share_basis": "boss" if m.get("ContributionBasis") == "BossMaxHp" else "group",
        "keep": clamp(m.get("CombatEndAutoResetSeconds"), 5, 600, 30) if m.get("CombatEndAutoResetEnabled", True) else 0,
        "colors": {"damage": hex_color(m.get("TotalDamageColor"), colors["damage"]), "dps": hex_color(m.get("DpsColor"), colors["dps"]),
                   "share": hex_color(m.get("ContributionColor"), colors["share"]), "time": hex_color(m.get("CombatTimeColor"), colors["time"]),
                   "power": hex_color(m.get("CombatPowerColor"), colors["power"])},
    }


CLASS_NAMES = {}  # classe par préfixe de sort (11 : Gladiateur…), remplie par load_skills : joueurs du fichier de combat


def load_skills():
    """(classe par préfixe de sort, nom de sort par code, icône officielle par code) ; vides si le fichier manque."""
    try:
        d = json.load(open(SKILLS_FILE, encoding="utf-8"))
        ints = lambda m: {int(k): v for k, v in m.items()}
        CLASS_NAMES.update(ints(d["classes"]))
        return ints(d["classes"]), ints(d["skills"]), ints(d.get("icons", {}))
    except Exception as e:
        log("skills.json:", e)
        return {}, {}, {}


HISTORY_SKILLS = 16  # sorts gardés par joueur dans l'historique : ceux que montre son détail


def trim_snapshot(snap):
    """Combat de l'historique allégé : par joueur, ses HISTORY_SKILLS sorts aux plus gros dégâts (tout ce que son détail
    affiche) et son plus gros coup (« Coup max », max_hit) ; les autres sorts remplissaient la mémoire et
    combat_history.json pour rien."""
    players = []
    for who, s, number, name, power in snap["players"]:
        skills = s.get("skills") or {}
        if len(skills) > HISTORY_SKILLS:
            top = sorted(skills.items(), key=lambda kv: -kv[1].get("damage", 0))[:HISTORY_SKILLS]
            s = {**s, "skills": dict(top), "max_hit": max([s.get("max_hit", 0)] + [k.get("max", 0) for k in skills.values()])}
        players.append((who, s, number, name, power))
    return {**snap, "players": players}


def load_history():
    """Combats gardés pour la fenêtre Historique (combat_history.json) ; les clés JSON des sorts redeviennent des nombres."""
    try:
        data = json.load(open(HISTORY_FILE, encoding="utf-8"))
    except Exception:
        return []
    out = []
    for snap in data[:HISTORY_KEEP]:
        try:
            players = [(who, {**s, "skills": {int(k): v for k, v in s["skills"].items()}}, tuple(number) if number else None, name, power)
                       for who, s, number, name, power in snap["players"]]
            out.append(trim_snapshot({**snap, "players": players}))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out


def save_history(history):
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False)
    os.replace(tmp, HISTORY_FILE)


def copy_image(im):
    """Met une image PIL dans le presse-papiers de Windows au format CF_DIB (Discord, Paint, Word la collent avec Ctrl+V),
    par ctypes, sans dépendance de plus. OSError si le presse-papiers reste pris par une autre application."""
    import ctypes, io
    from ctypes import wintypes
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "BMP")
    dib = buf.getvalue()[14:]  # un .bmp sans son en-tête de fichier (14 octets) : un DIB
    # Bibliothèques chargées à part : leurs prototypes ne touchent pas ctypes.windll, partagé avec le reste du programme.
    k32, u32 = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
    k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [wintypes.UINT, ctypes.c_size_t], wintypes.HGLOBAL
    k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wintypes.HGLOBAL], ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.SetClipboardData.argtypes, u32.SetClipboardData.restype = [wintypes.UINT, wintypes.HANDLE], wintypes.HANDLE
    handle = k32.GlobalAlloc(0x0002, len(dib))  # GMEM_MOVEABLE : exigé par le presse-papiers
    ptr = k32.GlobalLock(handle) if handle else None
    if not ptr:
        if handle:
            k32.GlobalFree(handle)
        raise OSError("mémoire du presse-papiers")
    ctypes.memmove(ptr, dib, len(dib))
    k32.GlobalUnlock(handle)
    for _ in range(10):  # une autre application peut tenir le presse-papiers un court instant
        if u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        k32.GlobalFree(handle)
        raise OSError("presse-papiers occupé")
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(8, handle):  # CF_DIB ; réussi, la mémoire appartient au système
            k32.GlobalFree(handle)
            raise OSError("presse-papiers refusé")
    finally:
        u32.CloseClipboard()


class Tips:
    """Infobulles d'un canevas : un texte par élément, affiché après un court survol (DELAY), caché au départ de la souris
    ou au clic. Qui dessine l'élément le souligne de pointillés, pour qu'on sache qu'on peut le survoler. Les canevas
    redessinés vident leurs infobulles (clear) à chaque dessin."""
    DELAY = 450

    def __init__(self, canvas, colors, font, on_shown=None):
        self.c, self.colors, self.font, self.on_shown = canvas, colors, font, on_shown
        self.texts = {}
        self.win = self.pending = self.text = None
        canvas.bind("<Motion>", self.motion, add="+")
        canvas.bind("<Leave>", lambda e: self.hide(), add="+")
        canvas.bind("<ButtonPress>", lambda e: self.hide(), add="+")

    def clear(self):
        self.texts.clear()

    def add(self, items, text):
        key = f"tip_{len(self.texts)}"
        self.texts[key] = text
        for item in items if isinstance(items, (list, tuple)) else [items]:
            self.c.addtag_withtag(key, item)
        return key

    def motion(self, e):
        tags = [t for i in self.c.find_overlapping(e.x, e.y, e.x, e.y) for t in self.c.gettags(i)]
        text = next((self.texts[t] for t in reversed(tags) if t in self.texts), None)
        if text == self.text:
            return
        self.hide()
        self.text = text
        if text:
            self.pending = self.c.after(self.DELAY, lambda: self.show(e.x_root, e.y_root))

    def show(self, x, y):
        import tkinter as tk
        self.pending = None
        if not self.text:
            return
        bg, fg, rim = self.colors()
        w = tk.Toplevel(self.c)
        w.withdraw()  # préparée cachée : placée avant d'apparaître
        w.overrideredirect(True)
        w.transient(self.c.winfo_toplevel())  # rattachée à sa fenêtre : toujours au-dessus d'elle, même au premier plan
        w.attributes("-topmost", True)
        w.configure(bg=rim)
        tk.Label(w, text=self.text, bg=bg, fg=fg, font=self.font, justify="left", wraplength=340, padx=9, pady=6).pack(padx=1, pady=1)
        w.update_idletasks()
        w.geometry(f"+{max(0, min(x + 14, w.winfo_screenwidth() - w.winfo_reqwidth() - 8))}+{y + 18}")
        w.deiconify()
        w.lift()
        self.win = w
        if self.on_shown:
            self.on_shown()

    def hide(self):
        if self.pending:
            self.c.after_cancel(self.pending)
            self.pending = None
        if self.win is not None:
            self.win.destroy()
            self.win = None
        self.text = None


class SkillIcons:
    """Icônes officielles des sorts (CDN de l'armurerie) : téléchargées en arrière-plan à la première demande, gardées
    dans le dossier icons, puis réduites à la taille voulue. None tant qu'une icône n'est pas là."""

    def __init__(self, names):
        self.names = names     # code -> nom du fichier sur le CDN
        self.dir = os.path.join(DATA_DIR, "icons")
        self.photos = {}       # (code, taille) -> PhotoImage (gardée : Tk ne garde pas les images)
        self.pending = set()

    def get(self, code, size):
        key = (code, size)
        if key in self.photos:
            return self.photos[key]
        stem = self.names.get(code)
        if not stem:
            return None
        path = os.path.join(self.dir, stem + ".png")
        if not os.path.exists(path):
            if stem not in self.pending:
                self.pending.add(stem)
                threading.Thread(target=self._download, args=(stem, path), daemon=True).start()
            return None
        try:
            from PIL import Image, ImageTk
            self.photos[key] = ImageTk.PhotoImage(Image.open(path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS))
        except Exception as e:
            log("icône", stem, repr(e))
            self.names.pop(code, None)
            return None
        return self.photos[key]

    def _download(self, stem, path):
        import urllib.request
        try:
            os.makedirs(self.dir, exist_ok=True)
            with urllib.request.urlopen(SKILL_ICON_URL.format(stem), timeout=15) as r:
                data = r.read()
            with open(path + ".part", "wb") as f:
                f.write(data)
            os.replace(path + ".part", path)
        except Exception as e:
            log("icône", stem, repr(e))


class ClassIcons:
    """Emblème de la classe d'un joueur (comme NotMeter) : l'emblème officiel, téléchargé une fois dans le dossier icons, recadré,
    puis teinté de la couleur de la classe (sa silhouette) à la taille voulue. None tant qu'il n'est pas là."""

    def __init__(self):
        self.dir = os.path.join(DATA_DIR, "icons")
        self.photos = {}       # (classe, taille, couleur) -> PhotoImage (Tk) ; (classe, taille, couleur, "pil") -> image Pillow
        self.fetching = False  # les 8 emblèmes manquants, téléchargés ensemble une fois par session

    def _image(self, cls, size, color):
        """L'emblème en image Pillow RGBA size×size, teinté de color ; None s'il manque."""
        key = (cls, size, color, "pil")
        if key in self.photos:
            return self.photos[key]
        if not isinstance(cls, int) or not 11 <= cls <= 18:
            return None
        path = os.path.join(self.dir, f"class-emblem-{cls - 10}.webp")
        if not os.path.exists(path):
            # Tous d'un coup dès le premier qui manque : un joueur hors de la partie visible de l'overlay a quand même son
            # emblème dans le tableau en image (sinon téléchargé seulement à la copie, donc absent de celle-ci).
            if not self.fetching:
                self.fetching = True
                threading.Thread(target=self._download_all, daemon=True).start()
            return None
        try:
            from PIL import Image, WebPImagePlugin  # noqa: F401 - le format WebP déclaré seul (pas tous les formats de Pillow)
            src = Image.open(path).convert("RGBA")
            alpha = src.getchannel("A")
            box = alpha.getbbox()
            if box:
                src, alpha = src.crop(box), alpha.crop(box)
            scale = size / max(src.size)
            dims = (max(1, round(src.width * scale)), max(1, round(src.height * scale)))
            alpha = alpha.resize(dims, Image.Resampling.LANCZOS)
            tinted = Image.new("RGBA", dims, color)
            tinted.putalpha(alpha)
            out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            out.paste(tinted, ((size - dims[0]) // 2, (size - dims[1]) // 2), tinted)
        except Exception as e:
            log_rare(("emblème", cls), "emblème de classe", cls, repr(e))
            return None
        self.photos[key] = out
        return out

    def get(self, cls, size, color):
        key = (cls, size, color)
        if key in self.photos:
            return self.photos[key]
        img = self._image(cls, size, color)
        if img is None:
            return None
        try:
            from PIL import ImageTk
            self.photos[key] = ImageTk.PhotoImage(img)
        except Exception as e:
            log_rare(("emblème", cls), "emblème de classe", cls, repr(e))
            return None
        return self.photos[key]

    def _download_all(self):
        for cls in range(11, 19):
            path = os.path.join(self.dir, f"class-emblem-{cls - 10}.webp")
            if not os.path.exists(path):
                self._download(cls, path)

    def _download(self, cls, path):
        import urllib.request
        try:
            os.makedirs(self.dir, exist_ok=True)
            req = urllib.request.Request(CLASS_EMBLEM_URL.format(cls - 10), headers={"User-Agent": f"AION2-pet-meter/{VERSION}"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
            with open(path + ".part", "wb") as f:
                f.write(data)
            os.replace(path + ".part", path)
        except Exception as e:
            log_rare(("emblème", cls), "emblème de classe", cls, repr(e))


class Live:
    """Compteur de dégâts en direct, comme un DPS meter : dès que tu frappes, les dégâts de chaque joueur sur ta cible
    principale (la plus grosse de celles que tu frappes : le boss, pas ses adds), avec le détail de leurs sorts, depuis le
    premier coup reçu par cette cible (même avant le tien) jusqu'à sa mort, ou 15 s sans coup de ta part. Seuls comptent
    les joueurs à portée : le serveur n'envoie que ce qui est près de toi. Les invocations comptent pour leur maître (donné
    par leur apparition, sinon même classe et même échelle de puissance ; jamais un joueur). Noms et puissance de combat :
    apparitions des joueurs. En mémoire seulement : rien n'est écrit ni envoyé."""

    def __init__(self):
        self.lock = threading.Lock()
        self.version = 0      # change à chaque coup compté : l'overlay ne redessine que s'il a bougé
        self.casters = {}     # joueur qui lance des sorts -> (classe, échelle) : sert à rattacher les invocations
        self.numbers = {}     # joueur -> numéro dans sa classe (« Templier 2 »), quand son nom n'est pas connu
        self.owners = {}      # invocation -> son maître (lu à son apparition, ou reconnu à la signature de son échelle)
        self.names = {}       # joueur -> (nom, puissance de combat), lus à son apparition
        self.sigs = {}        # joueur connu (nommé, ou toi : « me ») -> signature de son échelle (voir scale_sig)
        self.maxhp = {}       # créature -> PV max (lus à son apparition) : contribution en % des PV du boss
        self.history = []     # combats finis, du plus récent au plus ancien (instantanés du tableau) : fenêtre Historique
        self.history_version = 0
        self.my_power = None  # ta puissance de combat
        self.keep = 30.0      # secondes où le tableau reste affiché après le combat (0 : jusqu'au prochain) ; réglage Combat
        self.pre = {}         # hors combat : cible -> {joueur: stats} des coups des autres, repris si tu rejoins leur combat
        self.pruned = 0.0     # dernier ménage de pre
        self.trimmed = 0.0    # dernier ménage des cibles d'un combat qui dure (voir trim)
        self.gap_checked = 0.0  # dernière vérification de la fin du combat (tick)
        self.reset()

    def reset(self):
        # Numéros dans la classe (« Templier 2 ») repartis de 1 à chaque combat, pour les seuls joueurs encore retenus hors
        # combat (repris par adopt) : au fil d'une longue session, ils grossissaient et montaient sans fin.
        numbers, per_class = {}, {}
        for rows in self.pre.values():
            for who in rows:
                if who in self.numbers and who not in numbers:
                    cls = self.numbers[who][0]
                    per_class[cls] = per_class.get(cls, 0) + 1
                    numbers[who] = (cls, per_class[cls])
        self.numbers = numbers
        self.start = self.last = 0.0
        self.ended = None     # fin du combat (ton dernier coup), None pendant le combat
        self.targets = {}     # cible -> {joueur: stats}
        self.mine = {}        # cible -> tes dégâts : la cible principale est celle que tu frappes le plus
        self.spans = {}       # cible -> [ton premier, ton dernier coup]
        self.codes = {}       # cible -> code de créature
        self.casts = {}       # joueur -> {sort: utilisations} pendant le combat
        self.cast_log = {}    # joueur -> [(heure, sort, forme)] pendant le combat : la rotation de chacun, pour le Builder
        self.boss_hits = []   # (heure, monstre, sort, cible) pendant le combat : qui le boss frappe (alerte d'aggro)

    def summon(self, entity, owner):
        with self.lock:
            if len(self.owners) > 5000:
                self.owners.clear()
            self.owners[entity] = owner

    def max_hp(self, entity, hp):
        with self.lock:
            if len(self.maxhp) > 3000:
                self.maxhp.clear()
            self.maxhp[entity] = hp

    def player(self, entity, name, power):
        with self.lock:
            if len(self.names) > 5000:
                self.names.clear()
            self.names[entity] = (name, power)

    def cast(self, actor, skill, me=None, form=None, now=None):
        if skill >= 10_000_000:
            with self.lock:
                if actor in self.owners:  # invocation : ses sorts ne font pas d'elle un joueur, son maître compte
                    return
                if actor not in self.casters:
                    self.casters[actor] = (skill // 1_000_000, None)
                    if len(self.casters) > 2000:
                        self.casters.clear()
                if self.start and self.ended is None:  # utilisations de chaque sort pendant le combat (détail d'un joueur)
                    who = "me" if actor == me else actor
                    used = self.casts.setdefault(who, {})
                    used[skill_base(skill)] = used.get(skill_base(skill), 0) + 1
                    timeline = self.cast_log.setdefault(who, [])
                    if len(timeline) < CAST_LOG_MAX:  # lancers datés : la rotation de chaque joueur du groupe
                        timeline.append((time.time() if now is None else now, skill_base(skill), form))

    def merge(self, summon, owner):
        """Une invocation reconnue après coup : ses lignes déjà comptées passent à son maître (sous verrou)."""
        self.numbers.pop(summon, None)
        for rows in self.targets.values():
            lost = rows.pop(summon, None)
            if lost is None:
                continue
            s = rows.get(owner)
            if s is None:
                rows[owner] = lost
                continue
            for key in ("damage", *HIT_COUNTS):
                s[key] += lost.get(key, 0)
            s["first"], s["last"] = min(s["first"], lost["first"]), max(s["last"], lost["last"])
            for code, k in lost["skills"].items():
                d = s["skills"].setdefault(code, {**dict.fromkeys(HIT_COUNTS, 0), "damage": 0, "max": 0})
                for key in ("damage", *HIT_COUNTS):
                    d[key] += k.get(key, 0)
                d["max"] = max(d["max"], k["max"])
        self.version += 1

    def guess_owner(self, target, cls, scale, mobs):
        """Maître d'une invocation que son apparition ne donne pas : le seul joueur de sa classe au combat (ou celui de même
        échelle de puissance s'ils sont plusieurs) ; None sinon. « me » pour toi."""
        classes = {who: s["cls"] for who, s in self.targets.get(target, {}).items() if who not in mobs}
        classes.update({c: cs[0] for c, cs in self.casters.items() if c not in mobs and c not in classes})
        same = [who for who, c in classes.items() if c == cls]
        if len(same) == 1:
            return same[0]
        return next((who for who in same if self.casters.get(who) == (cls, scale)), None)

    def hit(self, target, actor, skill, crit, scale, damage, now, own, mobs, me=None, angle=None, marks=0):
        """Un coup lu dans le trafic ; own : coup à toi (toi ou ton invocation). Une créature (apparue en 41 36) n'est jamais
        un joueur : ses coups vont à son maître (donné par son apparition, sinon deviné), ceux de ses sorts de créature
        compris ; sans maître trouvé, ils ne comptent pas."""
        if actor == target or damage <= 0:
            return
        cls = skill // 1_000_000 if skill >= 10_000_000 else None
        sig = scale_sig(scale)
        with self.lock:
            known = actor == me or actor in self.names
            if known and sig is not None and cls is not None:
                if len(self.sigs) > 5000:
                    self.sigs.clear()
                self.sigs["me" if actor == me else actor] = sig
            owner = self.owners.get(actor)
            if owner is None and not known and self.start and self.ended is None:
                # Invocation dont l'apparition ne donne pas le maître : une créature (apparue en 41 36, jamais un joueur
                # qu'on n'aurait pas vu apparaître) rattachée au joueur connu qui a la même signature d'échelle (ses 3
                # derniers chiffres), sinon au seul joueur de sa classe au combat.
                same = [who for who, g in self.sigs.items() if g == sig] if sig is not None else []
                if len(same) == 1 and actor in mobs:
                    owner = same[0]
                elif actor in mobs and cls is not None:
                    owner = self.guess_owner(target, cls, scale, mobs)
                if owner is not None:
                    self.owners[actor] = owner
                    self.merge(actor, "me" if owner in ("me", me) else owner)
            if owner is not None:  # invocation : ses coups vont à son maître, avec la classe du maître
                if owner in mobs:
                    return  # invocation d'un monstre
                own = own or owner in ("me", me)
                actor = owner
                row = self.targets.get(target, {}).get("me" if own else owner)
                cls = self.casters.get(owner, (None,))[0] or (row["cls"] if row else None) or cls or 0
            elif cls is None or actor in mobs:
                if self.start and self.ended is None and len(self.boss_hits) < BOSS_HITS_MAX:
                    self.boss_hits.append((now, actor, skill, target))  # qui le monstre frappe : alerte d'aggro
                return  # coup de monstre, ou créature sans maître trouvé
            elif actor in self.casters:
                self.casters[actor] = (cls, scale)
            waiting = False
            if own:
                who = "me"
                if not self.start or self.ended is not None or now - self.active_until() > FIGHT_GAP:
                    self.reset()
                    self.start = now
                    self.adopt(now, mobs)
                self.last = now
                self.mine[target] = self.mine.get(target, 0) + damage
                span = self.spans.setdefault(target, [now, now])
                span[1] = now
                if target not in self.codes and target in mobs:
                    self.codes[target] = mobs[target]
            else:
                who = actor if actor in self.casters else next(
                    (c for c, cs in self.casters.items() if cs == (cls, scale)), actor)
                # Pas de combat à toi en cours : les coups des autres seuls n'ouvrent rien et ne s'affichent pas ; ils sont
                # retenus cible par cible, pour compter leur combat depuis son début si tu le rejoins.
                waiting = not self.start or self.ended is not None
            if waiting and len(self.pre) >= PRE_TARGETS and target not in self.pre:
                return
            rows = (self.pre if waiting else self.targets).setdefault(target, {})
            s = rows.get(who)
            if s is None:
                s = rows[who] = {**dict.fromkeys(HIT_COUNTS, 0), "damage": 0, "cls": cls, "first": now, "last": now, "skills": {}}
                if who != "me" and who not in self.numbers:  # (classe, numéro dans la classe)
                    self.numbers[who] = (cls, 1 + sum(1 for c, _ in self.numbers.values() if c == cls))
            # sorts de créature des invocations : une seule ligne « Invocations » (code 0) dans le détail
            code = skill_base(skill) if skill >= 10_000_000 else 0
            k = s["skills"].get(code)
            if k is None:  # (plus de dict neuf jeté à chaque coup : c'est le message le plus fréquent)
                k = s["skills"][code] = {**dict.fromkeys(HIT_COUNTS, 0), "damage": 0, "max": 0}
            s["damage"] += damage
            s["last"] = now
            k["damage"] += damage
            if damage > k["max"]:
                k["max"] = damage
            # coup, critique, de dos, parfait, puissant, multiple : comptés pour le joueur et pour le sort, en une boucle
            for key, n in zip(HIT_COUNTS, (1, crit, angle == 1, marks & HIT_PERFECT, marks & HIT_POWERFUL, marks & HIT_MULTI)):
                if n:
                    s[key] += 1
                    k[key] += 1
            if not waiting:
                self.version += 1

    def who(self, entity, me):
        """(nom ou « Classe n », joueur ?) d'une entité ; (« me », True) pour toi ; (None, False) pour une créature (sous verrou)."""
        if entity == me:
            return "me", True
        name = self.names.get(entity, (None,))[0]
        if name:
            return name, True
        if entity in self.casters:
            cls, n = self.numbers.get(entity, (self.casters[entity][0], None))
            label = CLASS_NAMES.get(cls, "?")
            return (f"{label} {n}" if n else label), True
        return None, False

    def labels(self, entities, me):
        """who pour plusieurs entités (prend le verrou) : pour le combat écrit pour le Builder."""
        with self.lock:
            return {e: self.who(e, me) for e in entities}

    def aggro_alert(self, now, me):
        """Alerte de perte d'aggro (vue Combat) : None hors combat, "" sans perte récente, sinon qui le boss frappe à ta
        place (ses attaques habituelles sur toi, pas ses sorts de zone ni ceux qu'il lance au hasard)."""
        with self.lock:
            if not self.start or self.ended is not None or me is None:
                return None
            main = self.main()
            if main is None:
                return ""
            attacks = boss_attacks(self.boss_hits, main, lambda e: self.who(e, me)[1])
            recent = [a for a in aggro_losses(attacks, me) if AGGRO_WINDOW < now - a[0] <= AGGRO_SHOW]
            if not recent:
                return ""
            return self.who(recent[-1][2], me)[0] or "?"

    def boss_kill(self, entity):
        """Code de la créature si sa mort est celle d'un boss tué avec toi, sinon None : ta cible principale, que tu as frappée
        pendant au moins BOSS_MIN_SPAN secondes (comme un combat de boss) ; jamais un mannequin."""
        with self.lock:
            if not self.start or entity != self.main():
                return None
            me = (self.targets.get(entity) or {}).get("me")
            if not me or me.get("damage", 0) <= 0 or me["last"] - me["first"] < BOSS_MIN_SPAN:
                return None
            code = self.codes.get(entity, 0)
            return code if code and code not in TRAINING_DUMMIES else None

    def adopt(self, now, mobs):
        """Ton combat commence (sous verrou) : les coups des autres sur les cibles qu'ils frappaient juste avant (sans pause de
        plus de 15 s) sont repris, comme si tu étais là depuis leur premier coup. Pas sur un mannequin : chacun s'y entraîne
        seul, son combat n'est pas le tien."""
        for target, rows in self.pre.items():
            if rows and mobs.get(target) not in TRAINING_DUMMIES and now - max(s["last"] for s in rows.values()) <= FIGHT_GAP:
                self.targets[target] = rows
        self.pre = {}

    def finish(self, at):
        """Fin du combat (sous verrou) : gardé dans l'historique s'il méritait le tableau (boss, mannequin, ou à plusieurs)."""
        self.ended = at
        self.version += 1
        main = self.main()
        if main is not None and self.worth(main):
            snap = trim_snapshot(self._board(main))
            snap.update(t=self.ended, me=FIGHTS.name)
            self.history.insert(0, snap)
            del self.history[HISTORY_KEEP:]
            self.history_version += 1

    def died(self, entity, now):
        """Une mort (42 36) : celle de ta cible principale finit le combat tout de suite (le tableau se fige, les coups qui
        suivent n'y entrent plus) ; le suivant commence à ton prochain coup, même sur un boss voisin."""
        with self.lock:
            self.pre.pop(entity, None)
            if self.start and self.ended is None and entity == self.main():
                self.finish(now)

    def tick(self, now):
        with self.lock:
            # Fin du combat après 15 s sans coup : vérifiée quatre fois par seconde au plus. tick vient à chaque message, et
            # la recherche de la cible principale (active_until) reparcourt toutes les cibles du combat et leurs joueurs.
            if self.start and self.ended is None and abs(now - self.gap_checked) >= 0.25:
                self.gap_checked = now
                until = self.active_until()
                if now - until > FIGHT_GAP:
                    self.finish(until)
            if self.pre and now - self.pruned > 1.0:  # hors combat : on oublie les cibles que plus personne ne frappe
                self.pruned = now
                self.pre = {t: rows for t, rows in self.pre.items() if now - max((s["last"] for s in rows.values()), default=0) <= FIGHT_GAP}
            if self.start and self.ended is None and now - self.trimmed > 10.0:
                self.trimmed = now
                self.trim(now)

    def trim(self, now):
        """Combat qui dure (un farm sans pause de 15 s ne finit jamais) : les cibles que plus personne ne frappe depuis
        TARGET_IDLE s, sauf ta cible principale (le boss, même pendant une phase où il ne prend rien), sont oubliées avec
        leurs joueurs et leurs sorts, et les lancers des joueurs qui ne frappent plus rien de ce qui reste (sous verrou).
        Sinon chaque monstre du farm (et chaque cible des joueurs autour) restait en mémoire, et chaque recherche de la cible
        principale les reparcourait tous."""
        main = self.main()
        idle = [t for t, rows in self.targets.items()
                if t != main and now - max((s["last"] for s in rows.values()), default=0) > TARGET_IDLE]
        for t in idle:
            del self.targets[t]
            self.mine.pop(t, None)
            self.spans.pop(t, None)
            self.codes.pop(t, None)
        if idle:
            active = {who for rows in self.targets.values() for who in rows}
            for log_ in (self.casts, self.cast_log):
                for who in [w for w in log_ if w != "me" and w not in active]:
                    del log_[who]

    def main(self):
        """Ta cible principale : la plus grosse de celles que tu frappes et que le groupe frappe vraiment (voir main_target),
        sous verrou."""
        return main_target(self.mine, self.maxhp, self.totals())

    def totals(self):
        """Dégâts de tout le monde sur chaque cible du combat (sous verrou)."""
        return {t: sum(s["damage"] for s in rows.values()) for t, rows in self.targets.items()}

    def group_damage(self):
        """Comme totals, pour le combat écrit pour le Builder (prend le verrou)."""
        with self.lock:
            return self.totals()

    def active_until(self):
        """Dernier coup qui fait durer le combat (sous verrou) : le tien, ou celui de n'importe qui sur ta cible principale.
        Si tu ne frappes plus pendant 15 s (mort, contrôle, phase) mais que le groupe tape encore le boss, le combat continue,
        comme dans NotMeter."""
        main = self.main()
        rows = self.targets.get(main, {}) if main is not None else {}
        return max([self.last] + [s["last"] for s in rows.values()])

    def showing(self, now=None):
        """Le tableau mérite l'overlay : un boss ou le mannequin (cible frappée 8 s, ou à plusieurs), pendant le combat et
        le temps réglé après (menu Combat)."""
        now = time.time() if now is None else now
        with self.lock:
            main = self.main()
            if main is None or (self.ended is not None and self.keep and now - self.ended > self.keep):
                return False
            return self.worth(main)

    def worth(self, main):
        """Cible qui mérite le tableau : le mannequin, une cible frappée depuis 8 s, ou frappée à plusieurs (sous verrou)."""
        first, last = self.spans.get(main, (0, 0))
        return (self.codes.get(main) in TRAINING_DUMMIES or last - first >= LIVE_BOSS_SPAN
                or len(self.targets.get(main, {})) >= 2)

    def board(self):
        """Instantané pour l'affichage : cible, durée, total et joueurs triés (copies, hors verrou)."""
        with self.lock:
            main = self.main()
            return None if main is None else self._board(main)

    def _board(self, main):
        rows = self.targets.get(main, {})
        first = min((s["first"] for s in rows.values()), default=self.start)
        last = max((s["last"] for s in rows.values()), default=self.last)

        def skills(who, s):  # copie, avec les utilisations de chaque sort
            used = self.casts.get(who, {})
            return {c: {**v, "casts": used.get(c, 0)} for c, v in s["skills"].items()}
        # (joueur, stats, (classe, numéro), nom ou None, puissance de combat ou None)
        players = [(who, {**s, "skills": skills(who, s)}, self.numbers.get(who),
                    *((None, self.my_power) if who == "me" else self.names.get(who, (None, None))))
                   for who, s in sorted(rows.items(), key=lambda kv: -kv[1]["damage"])]
        return {"code": self.codes.get(main, 0), "duration": max(1.0, last - first), "ended": self.ended is not None,
                "total": sum(s["damage"] for s in rows.values()), "max_hp": self.maxhp.get(main), "players": players}

    def roster(self, target, my_name):
        """Joueurs du combat sur cette cible, pour le fichier du combat (Aion 2 Builder), toi compris : nom (None s'il n'est
        pas apparu près de toi), classe (préfixe de ses sorts), numéro dans sa classe, puissance de combat, dégâts, DPS et
        part sur le combat du tableau (du premier au dernier coup de quiconque sur la cible), sorts principaux.
        None si le compteur n'a pas ce combat (remis à zéro entre-temps)."""
        with self.lock:
            if target not in self.targets:
                return None
            b = self._board(target)
            first = min((s["first"] for s in self.targets[target].values()), default=self.start)
            timelines = {who: list(t) for who, t in self.cast_log.items()}
            used = {who: dict(u) for who, u in self.casts.items()}
        dur, total = b["duration"], max(b["total"], 1)
        players = []
        for who, s, number, name, power in b["players"]:
            # Tous ses sorts (ceux qui ne frappent pas compris : buffs, protections), et ses lancers datés depuis le début du
            # combat du groupe : Aion 2 Builder analyse sa rotation comme la tienne.
            skills = dict(s["skills"])
            for code, n in used.get(who, {}).items():
                skills.setdefault(code, {"damage": 0, "hits": 0, "casts": n})
            top = sorted(skills.items(), key=lambda kv: (-kv[1]["damage"], -kv[1].get("casts", 0)))[:40]
            players.append({
                "me": who == "me", "name": my_name if who == "me" else name, "cls": s["cls"], "class": CLASS_NAMES.get(s["cls"]),
                "number": number[1] if number else None, "power": power, "damage": s["damage"], "dps": round(s["damage"] / dur),
                "share": round(s["damage"] / total, 4), "hits": s["hits"], "crits": s["crits"],
                "skills": [{"code": c, "damage": k["damage"], "hits": k["hits"], "casts": k.get("casts", 0)} for c, k in top],
                "timeline": [[round(t - first, 2), c, f] for t, c, f in timelines.get(who, []) if t >= first - 5]})
        return {"duration": round(dur, 1), "damage": b["total"], "players": players}


LIVE = Live()


# Chemin de chaque message (CPU). Enregistrements du 28/10/2026 : mouvements (1d 37) et horloge (00 36) font 21 à 38 % des
# messages, et la moitié des messages n'a rien que le Pet Meter lise (PV 00 8d, 2b 38, 06 38…).
OP_QUIET = frozenset((b"\x1d\x37", b"\x00\x36"))  # mouvements, horloge : écartés dès leur code lu, hors enregistrement
QUIET_TICK = 0.5  # … ils ne font plus qu'avancer l'horloge des combats, deux fois par seconde au plus
OP_READ = frozenset((OP_HIT, OP_CAST, OP_STATS, OP_SHEET, OP_MAP, OP_GAIN, OP_SPAWN, OP_PLAYER, OP_POWER, OP_DEATH, OP_CRYSTAL,
                     OP_ITEM, OP_INVENTORY, OP_SELF, OP_GATHER, OP_GATHER_LOGIN, OP_GATHER_TALLY, OP_STATE))  # lus par handle


class Decoder:
    """Байты -> события ("state", levels, points) / ("gain", id, amount)."""

    def __init__(self, emit):
        self.emit = emit
        FIGHTS.emit = emit
        self.streams = {}
        self.segments = 0  # paquets lus : l'âge d'un flux se compte en paquets (pas d'heure à lire par paquet)
        self.quiet_at = 0.0  # dernière avancée de l'horloge des combats par un message écarté
        self.mobs = {}     # entité -> code de créature (apparitions récentes)
        self.deaths = []   # [(heure, code)] des dernières morts, pour les cristaux
        self.last_death = 0.0  # heure de la dernière mort d'un monstre (pour les Kinah)
        # « Le jeu a changé » : sur la fenêtre en cours, messages du jeu lus, ceux dont le code est connu, octets reçus, et les
        # codes inconnus les plus vus (64 au plus) ; changed : l'alerte est montrée.
        self.health = {"at": time.time(), "frames": 0, "known": 0, "bytes": 0, "unknown": {}}
        self.changed = False

    def check_health(self, now):
        """Toutes les 2 min : du trafic du jeu (connexions d'AION2.exe) mais aucun message reconnu, pas même un mouvement ou
        l'horloge du serveur, qui arrivent sans arrêt en jeu : le jeu a changé ses messages (mise à jour). L'alerte part une
        fois, et s'efface dès que des messages connus reviennent."""
        h = self.health
        if now - h["at"] < HEALTH_WINDOW:
            return
        broken = (h["frames"] >= HEALTH_MIN_FRAMES or h["bytes"] >= HEALTH_MIN_BYTES) and h["known"] == 0
        if broken and not self.changed:
            self.changed = True
            top = sorted(h["unknown"].items(), key=lambda kv: -kv[1])[:16]
            self.emit(("game_changed", {"frames": h["frames"], "bytes": h["bytes"], "seconds": round(now - h["at"]),
                                        "codes": {op.hex(" "): n for op, n in top}}))
        elif self.changed and h["known"] > 0:
            self.changed = False
            self.emit(("game_changed", None))
        self.health = {"at": now, "frames": 0, "known": 0, "bytes": 0, "unknown": {}}

    def segment(self, conn, seq, data):
        self.segments += 1
        if not self.segments & 255:
            self.check_health(time.time())
        h = self.health
        h["bytes"] += len(data)
        st = self.streams.get(conn)
        if st is None:
            if len(self.streams) >= 8:  # connexions fermées (autre serveur, autre zone…) : leurs restes ne servent plus
                for old in [k for k, s in self.streams.items() if self.segments - s.used > 50_000]:
                    del self.streams[old]
            st = self.streams[conn] = Stream()
        st.used = self.segments
        for fr in st.add(seq, data):
            try:
                # Le code du message, lu une fois (longueur sur 1 octet le plus souvent) et sans copier le message : un
                # mouvement ou l'horloge s'arrête là, sans copie de son contenu, ni mise de côté, ni passage par handle.
                j = 1 if fr[0] < 0x80 else read_varint(fr, 0)[1]
                op = fr[j:j + 2]
                KNOWN_OPS.add(op)  # codes vus : retrouver le début d'un message après un trou dans le flux
                h["frames"] += 1
                if op in OP_QUIET or op in OP_READ:
                    h["known"] += 1
                elif len(h["unknown"]) < 64 or op in h["unknown"]:
                    h["unknown"][op] = h["unknown"].get(op, 0) + 1
                if op in OP_QUIET and RECORDER.f is None:
                    now = time.time()
                    if now - self.quiet_at >= QUIET_TICK:
                        self.quiet_at = now
                        self.tick(now)
                    continue
                for op, p in unpack(fr):
                    RECORDER.frame(op, p)
                    self.handle(op, p)
            except Exception as e:
                log_rare("frame", "frame:", e, fr[:32].hex())

    @staticmethod
    def tick(now):
        """L'horloge des combats et des fichiers écrits hors combat (fin d'un combat après 15 s sans coup, fiche, inventaire)."""
        FIGHTS.tick(now)
        LIVE.tick(now)
        SELF_SHEET.tick(now)
        INVENTORY.tick(now)

    def handle(self, op, p, now=None):
        """Un message du serveur : âmes, collection complète, apparitions / morts, cristaux, combats."""
        self.tick(time.time() if now is None else now)
        if op not in OP_READ:  # rien à en lire : sans la vingtaine de comparaisons qui suivent
            return
        if op == OP_HIT:
            FIGHTS.hit(p, self.mobs, now)
        elif op == OP_CAST:
            FIGHTS.cast(p, now)
        elif op in (OP_STATS, OP_SHEET):
            if op == OP_STATS:
                FIGHTS.stats(p)
            try:  # un format inattendu ne doit pas faire perdre la suite du paquet
                (SELF_SHEET.delta if op == OP_STATS else SELF_SHEET.sheet)(p)
            except (IndexError, ValueError) as e:
                log_rare("sheet-parse", "fiche de stats illisible :", e, p[:16].hex())
        elif op == OP_MAP and len(p) >= 8:
            FIGHTS.map = int.from_bytes(p[4:8], "little")
        elif op == OP_GAIN:
            kind, mid, amount = parse_gain(p)
            if kind != 1:
                log_rare(("gain", kind), "gain kind", kind, mid, amount)
            self.emit(("gain", mid, amount))
        elif op == OP_SPAWN:
            r = parse_spawn(p)
            if r:
                self.mobs[r[0]] = r[1]
                if len(self.mobs) > 3000:  # on oublie les plus anciennes
                    for k in list(self.mobs)[:1000]:
                        del self.mobs[k]
            owned = parse_owner(p)
            if owned:
                LIVE.summon(*owned)
            top = parse_max_hp(p)
            if top and r:
                LIVE.max_hp(r[0], top)
        elif op == OP_PLAYER:
            r = parse_player(p)
            if r:
                LIVE.player(*r)
        elif op == OP_POWER and len(p) >= 8:
            power = int.from_bytes(p[:8], "little")
            if 1_000 <= power < 10_000_000:
                LIVE.my_power = power
        elif op == OP_DEATH:
            dead = parse_death(p)
            # Un boss tué avec toi : envoyé à Aion 2 Todo, qui en tire les expéditions et raids de la semaine (boss finaux).
            killed = LIVE.boss_kill(dead)
            if killed:
                self.emit(("boss_kill", killed, dead))
            # La mort de ta cible principale (le boss) finit le combat tout de suite : tableau figé, combat écrit.
            LIVE.died(dead, time.time() if now is None else now)
            FIGHTS.died(dead)
            code = self.mobs.pop(dead, None)
            if code is not None:
                now = time.time()
                self.last_death = now
                self.deaths = [d for d in self.deaths if now - d[0] < CRYSTAL_WINDOW] + [(now, code)]
        elif op == OP_CRYSTAL:
            r = parse_crystal(p)
            if r:
                now = time.time()
                recent = [d for d in self.deaths if now - d[0] < CRYSTAL_WINDOW]
                codes = [c for t, c in reversed(recent)]
                self.deaths = recent[:-1]  # une mort ne sert qu'une fois (la plus récente)
                self.emit(("crystal", r[0], r[1], codes))
        elif op == OP_ITEM:
            bal = parse_kina(p)
            try:  # inventaire : un format inattendu ne doit pas faire perdre la suite du paquet
                changes = parse_item_changes(p)
            except (IndexError, ValueError) as e:
                changes = []
                log_rare("inv-parse", "changement d'inventaire illisible :", e, p[:16].hex())
            INVENTORY.changes(changes)
            if bal is None:  # message de plusieurs objets : le solde de Kinah était perdu
                bal = next((it["qty"] for it in changes if it["item"] == KINA_NUM and it["op"] != 2 and it["cont"] == INV_BAG), None)
            if bal is not None:
                self.emit(("kina", bal, time.time() - self.last_death < KINA_WINDOW))
        elif op == OP_INVENTORY:
            try:
                INVENTORY.full(p)
            except (IndexError, ValueError) as e:
                log_rare("inv-parse", "inventaire illisible :", e, p[:16].hex())
        elif op == OP_SELF:
            name, server = parse_self(p)
            if name:
                FIGHTS.set_me(read_varint(p, 0)[0], name)
                SELF_SHEET.name = name
                INVENTORY.name = name
                self.emit(("char", name, server))
        elif op == OP_GATHER:
            r = parse_gather(p)
            if r:
                self.emit(("gather",) + r)
        elif op in (OP_GATHER_LOGIN, OP_GATHER_TALLY) and len(p) >= 8:
            self.emit(("gather_count", int.from_bytes(p[:8], "little"), op == OP_GATHER_TALLY))
        elif op == OP_STATE:
            try:
                self.emit(("state",) + parse_state(p))
            except Exception as e:
                log_rare("state", "state parse:", e, p[:64].hex())


# ---------------------------------------------------------------- данные

NAME_CONFIRM = 2    # сколько раз имя должно совпасть в чате, чтобы считаться точным
PHRASE_CONFIRM = 3  # сколько убийств подряд должна встретиться строка, чтобы признать её системной
# Известные тексты строки «Имя: <текст> xN». Для других языков клиента текст
# выучивается сам: строка вида «A: B xN», появляющаяся при каждом убийстве.
SEED_PHRASES = {"получены очки духа": PHRASE_CONFIRM}


class Tracker:
    """Уровень и очки на текущем уровне, как их хранит сервер: при достижении
    порога уровень растёт, счётчик обнуляется; на макс. уровне сервер не считает,
    поэтому души сверх максимума копим отдельно в extra."""

    def __init__(self):
        self.levels, self.points, self.extra = {}, {}, {}
        # Имена зависят от языка клиента игры, поэтому хранятся по языкам:
        # {язык: {id: имя}} и {язык: {id: {имя: сколько раз прочитано в чате}}}
        self.names_by_lang, self.votes_by_lang = {}, {}
        self.phrases = dict(SEED_PHRASES)  # текст системной строки -> сколько раз встречен
        self.ocr_lang = None   # язык распознавания, на котором нашлась строка ("ru", "en-US")
        self.game_lang = None  # язык клиента игры, выбранный вручную; None - определить по чату
        self.ui_lang = None    # язык интерфейса: "en", "ru" или None - как в системе (иначе английский)
        self.recent, self.hidden = [], set()
        self.synced = None  # время последней синхронизации с сервером
        self.sync_key = None  # clé personnelle Aion 2 Todo (onglet Familiers > Pet Meter)
        self.theme = None     # thème de l'overlay (voir THEMES)
        self.layout = None    # affichage : "rings" (anneaux), "bar" (barre), "mini" (une ligne)
        self.pos = None
        # Kinah de monstres du jour, par perso : {"day": "AAAA-MM-JJ", "chars": {nom: kinah}}
        self.kina = {"day": game_day(), "chars": {}}
        self.kills = {"week": game_week(), "chars": {}}  # boss tués avec toi cette semaine : perso -> {code : nombre}
        self.kill_seen = set()  # entités déjà comptées (une mort peut arriver deux fois)
        self.kina_cap = KINA_CAP
        self.show_kina = False  # module Kinah : masqué par défaut (menu Kinah du jour → Afficher)
        self.kina_show_chosen = False
        self.auto_hide = True   # l'overlay se cache sans butin de familier…
        self.hide_after = 5     # … au bout de ces secondes ; il revient au survol ou au prochain butin
        self.record_fights = True  # combats écrits pour Aion 2 Builder
        self.record_all_fights = False  # aussi les combats ordinaires (pas seulement boss, mannequin, JcJ)
        self.char = None          # perso en jeu (nom), connu à l'entrée dans une zone
        self.kina_balance = None  # dernier solde vu pendant cette session
        # Récoltes du jour, par serveur (« #n° » : la limite est commune aux persos d'un serveur) ; tant que le serveur n'est
        # pas lu, par perso (« @nom ») : {"day": "AAAA-MM-JJ", "by": {clé: {"count", "failed", "items": {objet: qté}, "chars": []}}}
        # count = le compteur du serveur (récoltes commencées, ratées comprises), lu à l'entrée en jeu et à chaque récolte.
        self.gather = {"day": game_day(), "by": {}}
        self.gather_pending = None  # compteur de l'entrée en jeu, en attente du perso (qui arrive juste après)
        self.servers = {}         # perso -> n° de serveur, lu à l'entrée dans une zone
        self.width = 330          # largeur des vues Familiers et Récolte (le tableau de combat a la sienne)
        self.show_list = True     # liste des derniers monstres sous le dernier tué
        self.tips_seen = False    # une infobulle a déjà été vue : l'astuce du pied n'est plus utile
        self.detail_full = False  # détail d'un joueur avec toutes les colonnes (lien « + colonnes »)
        self.gather_toast = False  # récolte : petit message en bas à droite au lieu de l'overlay (menu Affichage), coupé par défaut
        self.day_logged = {}       # jour -> contenu déjà écrit dans GATHER_DIR (pour ne réécrire que ce qui change)
        self.client_id = os.urandom(8).hex()  # cette installation : le site additionne la récolte de chaque PC du compte
        self.last_gain = {}        # familier -> âmes de son dernier monstre (pour « ≈ N monstres »), le temps de la session
        self.kina_times = []       # (heure, Kinah) des monstres de la dernière demi-heure, pour l'heure du plafond
        self.pet_toast = False     # familiers : de même, un message cumulé pendant que tu farmes (menu Affichage), coupé par défaut
        self.ready_hint = False    # vue Combat : rappel des sorts prêts pas relancés (menu Affichage), coupé par défaut
        self.aggro_hint = False    # vue Combat : alerte quand le boss frappe un autre joueur à ta place (menu Affichage), coupée
        self.farm_rates = False    # rendement de la session, par heure (menu Affichage), coupé par défaut
        self.farm = self.new_farm()  # ce que la session a rapporté (depuis le lancement ou la dernière remise à zéro), pas gardé
        self.pace = {}  # familier -> [(heure, âmes)] depuis sa dernière pause : rythme du farm en cours, pas gardé
        self.hdv_key = "F9"        # touche du relevé HdV (⋯ → Outils), posée seulement pendant un relevé
        self.hdv_pos = None        # place de la pastille du relevé HdV (déplacée à la souris)
        self.hdv_auto = True       # relevé HdV : capture toute seule de la fenêtre du jeu, sans touche (⋯ → Outils)
        self.auras_pos = None      # place de la rangée d'auras (coin haut gauche des icônes), choisie avec « Placer les auras »
        self.capture_game_only = False  # capture limitée aux connexions du jeu (menu Outils, essai), coupée par défaut, prise au lancement
        self.auto_report = True   # « le jeu a changé » : signalement envoyé tout seul à Aion 2 Todo (menu Outils), une fois par version
        self.changed_reported = None  # version du Pet Meter dont le signalement automatique est déjà parti
        self.settings_changed = None  # réglages suivis entre tes PC (SYNCED_SETTINGS) : dernier changement (UTC ISO)
        self.settings_hash = None     # empreinte des réglages suivis, pour voir qu'ils ont changé
        self.settings_outbox = None   # réglages à envoyer (copie prise dans le fil de l'overlay), vidée par Syncer
        self.auto_update = True    # mise à jour installée en quittant (ou au lancement suivant), sans clic ; non : la pastille
        self.view_mode = "auto"   # vue choisie (pas « view » : c'est la méthode qui lit un familier) : "auto", ou verrouillée sur "pets" / "gather"
        self.auto_view = "pets"   # vue en mode auto : la dernière activité (monstre ou récolte)
        self.gather_times = []    # heures des récoltes de la session, pour le rythme
        self.combat = {**COMBAT_DEFAULTS, "colors": dict(COMBAT_DEFAULTS["colors"])}  # tableau de combat (menu ⋯ → Combat)
        self.combat_imported = False  # réglages de NotMeter déjà repris (une fois, au premier lancement)
        self.shared = load_shared_names()  # наша база data/names.json
        self.npc_pets = load_npc_pets()
        self.load()
        for lang, shared in self.shared.items():  # свои имена (переименованные, выученные) важнее базы
            self.names_by_lang[lang] = {**shared, **self.names_by_lang.get(lang, {})}

    @property
    def lang(self):
        """Язык клиента: выбранный вручную, иначе тот, на котором читается чат, иначе язык системы."""
        if self.game_lang:
            return self.game_lang
        if self.ocr_lang:
            return self.ocr_lang.split("-")[0]
        return ui_language()

    @property
    def names(self):
        return self.names_by_lang.setdefault(self.lang, {})

    @property
    def votes(self):
        return self.votes_by_lang.setdefault(self.lang, {})

    def load(self):
        try:
            d = json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception:
            return
        ints = lambda m: {int(k): v for k, v in m.items()}
        self.levels, self.points = ints(d.get("levels", {})), ints(d.get("points", {}))
        self.extra = ints(d.get("extra", {}))
        self.phrases.update(d.get("phrases", {}))
        self.ocr_lang = d.get("ocr_lang")
        self.game_lang = d.get("game_lang")
        names, votes = d.get("names", {}), d.get("votes", {})
        if names and all(k.isdigit() for k in names):  # старый формат без языков
            names, votes = {self.lang: names}, {self.lang: votes}
        self.names_by_lang = {lang: ints(m) for lang, m in names.items()}
        self.votes_by_lang = {lang: ints(m) for lang, m in votes.items()}
        self.ui_lang = d.get("ui_lang")
        self.recent = d.get("recent", [])
        self.hidden = set(d.get("hidden", []))
        self.synced = d.get("synced")
        self.sync_key = d.get("sync_key")
        self.theme = d.get("theme")
        self.layout = d.get("layout")
        self.pos = d.get("pos")
        self.kina = d.get("kina") or self.kina
        self.kills = d.get("kills") or self.kills
        # la v0.5.0 enregistrait 2 M par défaut : on ne garde le plafond que s'il a été choisi dans le menu
        self.kina_cap = d.get("kina_cap") if d.get("kina_cap_chosen") else KINA_CAP
        # avant la v0.7.5, « Afficher » était enregistré à vrai sans avoir été choisi : on ne le garde que s'il a été choisi
        self.kina_show_chosen = d.get("kina_show_chosen", False)
        self.show_kina = d.get("show_kina", False) if self.kina_show_chosen else False
        self.auto_hide = d.get("auto_hide", True)
        self.hide_after = d.get("hide_after", 5)
        self.record_fights = d.get("record_fights", True)
        self.record_all_fights = d.get("record_all_fights", False)
        self.client_id = d.get("client_id") or self.client_id
        self.char = d.get("char")
        self.gather = d.get("gather") or self.gather
        self.servers = d.get("servers", {})
        self.width = d.get("width", 330)
        self.show_list = d.get("show_list", True)
        self.tips_seen = d.get("tips_seen", False)
        self.detail_full = d.get("detail_full", False)
        self.gather_toast = d.get("gather_toast", False)
        self.pet_toast = d.get("pet_toast", False)
        self.ready_hint = d.get("ready_hint", False)
        self.aggro_hint = d.get("aggro_hint", False)
        self.farm_rates = d.get("farm_rates", False)
        self.capture_game_only = d.get("capture_game_only", False)
        self.hdv_key = d.get("hdv_key") if d.get("hdv_key") in HDV_KEYS else "F9"
        self.hdv_pos = d.get("hdv_pos")
        self.hdv_auto = d.get("hdv_auto", True)
        self.auras_pos = d.get("auras_pos")
        self.auto_report = d.get("auto_report", True)
        self.changed_reported = d.get("changed_reported")
        self.auto_update = d.get("auto_update", True)
        self.settings_changed = d.get("settings_changed")
        self.settings_hash = d.get("settings_hash")
        self.view_mode = d.get("view", "auto")
        saved = d.get("combat") or {}
        self.combat = {**self.combat, **saved, "colors": {**self.combat["colors"], **saved.get("colors", {})}}
        self.combat_imported = d.get("combat_imported", False)
        if d.get("combat_layout", 1) < 2:  # tableau plus compact depuis la v0.8.3 : tailles par défaut
            self.combat.update(width=COMBAT_DEFAULTS["width"], row_h=COMBAT_DEFAULTS["row_h"])
        if d.get("combat_layout", 1) < 3 and self.combat_imported:  # v0.8.9 : base de la contribution, reprise de NotMeter
            found = notmeter_combat_settings()
            if found:
                self.combat["share_basis"] = found["share_basis"]
        for mid in list(self.points):  # файлы старой версии копили очки без повышения уровня
            self.add_points(mid, 0)

    def settings_dict(self):
        """Réglages suivis entre tes PC (Aion 2 Todo) : affichage, combat, langues, options ; pas la position ni la clé."""
        return {k: sorted(self.hidden) if k == "hidden" else getattr(self, k) for k in SYNCED_SETTINGS}

    def settings_digest(self):
        import hashlib
        return hashlib.sha1(json.dumps(self.settings_dict(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]

    def apply_settings(self, s, updated):
        """Réglages plus récents venus de ton autre PC : repris tels quels (un type inattendu est ignoré), sans renvoi."""
        for k in SYNCED_SETTINGS:
            if k not in s:
                continue
            v, cur = s[k], getattr(self, k)
            if k == "combat" and isinstance(v, dict):
                self.combat = {**self.combat, **v, "colors": {**self.combat["colors"], **(v.get("colors") or {})}}
            elif k == "hidden" and isinstance(v, list):
                self.hidden = set(v)
            elif v is None or cur is None or type(v) is type(cur) or (isinstance(v, (int, float)) and isinstance(cur, (int, float))):
                setattr(self, k, v)
        self.settings_changed = updated
        self.settings_hash = self.settings_digest()

    def save(self):
        digest = self.settings_digest()
        if digest != self.settings_hash:
            # Premier passage avec la synchro : rien n'a « changé » (date 1970), les réglages déjà sur le site gardent la main ;
            # ensuite, un vrai changement fait d'ici, envoyé à Aion 2 Todo par Syncer.
            self.settings_changed = utc_iso() if self.settings_hash else SETTINGS_EPOCH
            self.settings_hash = digest
            self.settings_outbox = {"updated": self.settings_changed, "settings": json.loads(json.dumps(self.settings_dict()))}
        d = {"levels": self.levels, "points": self.points, "extra": self.extra,
             "names": self.own_names(), "votes": self.votes_by_lang,
             "phrases": self.phrases, "ocr_lang": self.ocr_lang,
             "game_lang": self.game_lang, "ui_lang": self.ui_lang,
             "recent": self.recent, "hidden": sorted(self.hidden),
             "synced": self.synced, "pos": self.pos, "sync_key": self.sync_key, "theme": self.theme, "layout": self.layout,
             "kina": self.kina, "kills": self.kills, "kina_cap": self.kina_cap, "kina_cap_chosen": self.kina_cap != KINA_CAP, "show_kina": self.show_kina, "kina_show_chosen": self.kina_show_chosen,
             "auto_hide": self.auto_hide, "hide_after": self.hide_after, "char": self.char, "gather": self.gather, "view": self.view_mode,
             "servers": self.servers, "width": self.width, "show_list": self.show_list,
             "tips_seen": self.tips_seen, "detail_full": self.detail_full, "gather_toast": self.gather_toast, "pet_toast": self.pet_toast,
             "ready_hint": self.ready_hint, "aggro_hint": self.aggro_hint, "farm_rates": self.farm_rates, "capture_game_only": self.capture_game_only, "auto_update": self.auto_update,
             "auto_report": self.auto_report, "changed_reported": self.changed_reported, "hdv_key": self.hdv_key, "hdv_pos": self.hdv_pos, "hdv_auto": self.hdv_auto, "auras_pos": self.auras_pos,
             "combat": self.combat, "combat_imported": self.combat_imported, "combat_layout": COMBAT_LAYOUT,
             "record_fights": self.record_fights, "record_all_fights": self.record_all_fights, "client_id": self.client_id,
             "settings_changed": self.settings_changed, "settings_hash": self.settings_hash}
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
        try:
            self.write_day_log()
        except Exception as e:  # le résumé du jour ne doit jamais empêcher d'enregistrer
            log("résumé du jour :", repr(e))

    @staticmethod
    def new_farm():
        """Rendement de la session remis à zéro : monstres (ceux qui donnent des âmes ou des cristaux), âmes, Kinah de
        monstres et récoltes (ratées comprises) depuis maintenant."""
        return {"t0": time.time(), "kills": 0, "souls": 0, "kinah": 0, "gathers": 0}

    @staticmethod
    def item_rank(code):
        """Rang d'une ressource : 1 normal, 2 « d'une grande pureté » / « fraîche », 3 « pur », 4 « éclatant » (jaune dans le
        jeu), d'après son nom anglais ; 1 pour un numéro inconnu."""
        try:
            en = (GATHER_ITEMS.get(int.from_bytes(bytes.fromhex(code), "little")) or ("", "", ""))[1]
        except ValueError:
            return 1
        return 4 if en.startswith("Radiant ") else 3 if en.startswith("Pure ") else 2 if en.startswith(("Fine ", "Fresh ")) else 1

    @staticmethod
    def day_item(code, qty):
        """Une ressource du résumé du jour : numéro du jeu, noms (fr, en, ru) s'ils sont connus, rang (1 normal,
        2 « d'une grande pureté » / « fraîche », 3 « pur », 4 « éclatant » ; d'après le nom anglais) et quantité."""
        try:
            num = int.from_bytes(bytes.fromhex(code), "little")
        except ValueError:
            num = None
        names = GATHER_ITEMS.get(num)
        en = names[1] if names else ""
        rank = 4 if en.startswith("Radiant ") else 3 if en.startswith("Pure ") else 2 if en.startswith(("Fine ", "Fresh ")) else 1
        return {"id": num, "names": list(names) if names else None, "rank": rank, "qty": qty}

    def day_parts(self):
        """Récolte et Kinah de monstres par jour de jeu : {jour: {"servers": {clé: compteur, ratées, rang supérieur, persos,
        ressources}, "kinah": {perso: Kinah}}}."""
        days = {}
        by = self.gather.get("by") or {}
        if by:
            days.setdefault(self.gather.get("day"), {})["servers"] = {
                key: {"count": e.get("count", 0), "failed": e.get("failed", 0), "better": e.get("better", 0),
                      "chars": e.get("chars", []),
                      "items": [self.day_item(code, qty) for code, qty in sorted(e.get("items", {}).items(), key=lambda x: -x[1])]}
                for key, e in by.items()}
        kinah = {name: amount for name, amount in (self.kina.get("chars") or {}).items() if amount > 0}
        if kinah:
            days.setdefault(self.kina.get("day"), {})["kinah"] = kinah
        return days

    def write_day_log(self):
        """Le résumé du jour pour la page Récolte d'Aion 2 Builder, dans GATHER_DIR\\AAAA-MM-JJ.json (jour de jeu, reset à
        07:00 UTC), gardé GATHER_KEEP_DAYS jours : par serveur, les récoltes du compteur du jeu (ratées comprises), les ratées
        et celles au rang supérieur vues par le Pet Meter, les persos et chaque ressource ; les Kinah de monstres par perso.
        Réécrit seulement quand il change. Le détail du jour part aussi vers Aion 2 Todo avec la synchro du jour (daily_payload),
        pour le voir depuis chacun de tes PC."""
        days = self.day_parts()
        for day, part in days.items():
            sig = json.dumps(part, sort_keys=True, ensure_ascii=False)
            if not day or self.day_logged.get(day) == sig:
                continue
            os.makedirs(GATHER_DIR, exist_ok=True)
            path = os.path.join(GATHER_DIR, f"{day}.json")
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                d = {}
            d.update(part, day=day, cap=GATHER_CAP, client=f"pet-meter {VERSION}")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            self.day_logged[day] = sig
            if len(self.day_logged) == 1:  # une fois par session : les jours trop anciens s'en vont
                limit = time.strftime("%Y-%m-%d", time.gmtime(time.time() - GATHER_KEEP_DAYS * 86400))
                for name in os.listdir(GATHER_DIR):
                    if name.endswith(".json") and name[:10] < limit:
                        try:
                            os.remove(os.path.join(GATHER_DIR, name))
                        except OSError:
                            pass

    def on_event(self, ev):
        if ev[0] == "state":
            self.levels, self.points = ev[1], ev[2]
            self.synced = time.strftime("%d.%m %H:%M")
        elif ev[0] == "gather":
            # ("gather", objet, quantité, ratée, supérieure) : le résultat d'une récolte (le compteur, lui, vient du serveur)
            _, item, qty, failed = ev[:4]
            self.farm["gathers"] += 1
            entry = self.gather_slot()
            if failed:
                entry["failed"] += 1
            else:
                entry["items"][item] = entry["items"].get(item, 0) + qty
                if len(ev) > 4 and ev[4]:  # réussie au rang supérieur
                    entry["better"] = entry.get("better", 0) + 1
            if not self.gather_toast:  # en mode discret, la récolte ne change pas la vue
                self.auto_view = "gather"
        elif ev[0] == "boss_kill":
            # ("boss_kill", code, entité) : un boss tué avec toi ; une même mort n'est comptée qu'une fois.
            _, code, entity = ev
            if self.char and entity not in self.kill_seen:
                self.kill_seen.add(entity)
                per = self.kills_week().setdefault(self.char, {})
                per[str(code)] = per.get(str(code), 0) + 1
        elif ev[0] == "gather_count":
            # ("gather_count", récoltes du jour, en jeu) : le compteur de la limite tenu par le serveur, récoltes faites
            # sans le Pet Meter comprises. À l'entrée en jeu il arrive avant le perso : gardé jusqu'à ce qu'on le connaisse.
            _, n, live = ev
            if n > 2 * GATHER_CAP:
                return
            if not live:
                self.gather_pending = n
                return
            entry = self.gather_slot()
            if n > entry["count"]:
                self.gather_times = [t for t in self.gather_times if time.time() - t < 1800] + [time.time()]
                if not self.gather_toast:
                    self.auto_view = "gather"
            entry["count"] = n
        elif ev[0] == "gain":
            _, mid, amount = ev
            self.farm["kills"] += 1  # une âme = un monstre à toi (0d 90, un par kill)
            if amount > 0:
                self.farm["souls"] += amount
                self.last_gain[mid] = amount
                track, now = self.pace.setdefault(mid, []), time.time()
                if track and now - track[-1][0] > PACE_GAP:
                    del track[:]  # une pause : le rythme repart de zéro
                track.append((now, amount))
                del track[:-300]
            SOULS.kill(mid, souls=amount)  # âmes par carte, pour Aion 2 Builder
            if not self.pet_toast:  # en mode discret, les âmes ne changent pas la vue
                self.auto_view = "pets"
            self.add_points(mid, amount)
            self.hidden.discard(mid)
            if mid in self.recent:
                self.recent.remove(mid)
            self.recent.insert(0, mid)
            del self.recent[30:]
        elif ev[0] == "site_state":
            if not self.synced or self.synced.startswith("site"):  # jamais par-dessus la collection du jeu
                self.levels, self.points = ev[1], ev[2]
                self.synced = "site " + time.strftime("%d.%m %H:%M")
        elif ev[0] == "crystal":
            self.farm["kills"] += 1  # familier au max : des cristaux à la place des âmes, mais un monstre de plus
            mid = self.maxed_pet(ev[1], ev[3])
            SOULS.kill(mid, crystals=ev[2] if mid is not None else 0)
            if mid is None:
                log_rare("crystal", "cristaux sans monstre connu:", ev[1:])
                return
            if not self.pet_toast:
                self.auto_view = "pets"
            self.levels[mid] = MAX_LEVEL  # des cristaux = familier forcément au max
            self.points[mid] = 0
            self.extra[mid] = self.extra.get(mid, 0) + ev[2]
            self.hidden.discard(mid)
            if mid in self.recent:
                self.recent.remove(mid)
            self.recent.insert(0, mid)
            del self.recent[30:]
        elif ev[0] == "char":
            if ev[1] != self.char:
                self.kina_balance = None  # autre perso : autre solde
                self.kina_times = []      # et un autre rythme
            self.char = ev[1]
            if len(ev) > 2 and ev[2]:
                self.servers[ev[1]] = ev[2]
                # récoltes comptées avant de connaître le serveur : rangées avec celles du serveur
                by = self.gather_today()
                early = by.pop(f"@{ev[1]}", None)
                if early:
                    entry = self.gather_slot()
                    entry["count"] = max(entry["count"], early["count"])  # compteurs du serveur : le plus récent est le plus grand
                    entry["failed"] += early["failed"]
                    entry["better"] = entry.get("better", 0) + early.get("better", 0)
                    for item, qty in early["items"].items():
                        entry["items"][item] = entry["items"].get(item, 0) + qty
            if self.gather_pending is not None:  # compteur reçu à l'entrée en jeu, juste avant le perso
                self.gather_slot()["count"] = self.gather_pending
                self.gather_pending = None
        elif ev[0] == "kina":
            _, bal, after_kill = ev
            gain = bal - self.kina_balance if self.kina_balance is not None else 0
            self.kina_balance = bal
            if gain > 0 and after_kill:
                day = self.kina_today()
                key = self.char or "?"
                day[key] = day.get(key, 0) + gain
                self.farm["kinah"] += gain
                now = time.time()
                self.kina_times = [x for x in self.kina_times if now - x[0] < 1800] + [(now, gain)]
        elif ev[0] == "vote":
            self.vote(*ev[1:])
        elif ev[0] == "phrase":
            self.phrases[ev[1]] = self.phrases.get(ev[1], 0) + 1
        elif ev[0] == "ocr_lang":
            self.ocr_lang = ev[1]

    def kina_today(self):
        """Kinah de monstres du jour par perso (remis à zéro au reset quotidien)."""
        today = game_day()
        if self.kina.get("day") != today:
            self.kina = {"day": today, "chars": {}}
        return self.kina["chars"]

    def kills_week(self):
        """Boss tués avec toi cette semaine, par perso puis par code (remis à zéro au reset du mercredi)."""
        week = game_week()
        if self.kills.get("week") != week:
            self.kills = {"week": week, "chars": {}}
        return self.kills["chars"]

    def kina_earned(self):
        return self.kina_today().get(self.char or "?", 0)

    def daily_payload(self):
        """Pour les tâches du jour d'Aion 2 Todo : les récoltes du jour par serveur (compteur du jeu) et les Kinah de monstres
        du jour par perso, avec le jour de jeu (reset à 07:00 UTC) ; None s'il n'y a rien à envoyer."""
        gather = [{"server": int(k[1:]), "count": e["count"]} for k, e in self.gather_today().items()
                  if k.startswith("#") and k[1:].isdigit() and e.get("count")]
        kinah = [{"name": n, "server": self.servers.get(n), "amount": a} for n, a in self.kina_today().items() if n != "?" and a > 0]
        # Boss tués cette semaine : le site compte ceux qui finissent une expédition ou un raid (ses tâches de la semaine).
        kills = [{"name": n, "server": self.servers.get(n), "week": game_week(), "boss": int(code), "count": c}
                 for n, per in self.kills_week().items() for code, c in per.items() if c > 0]
        # Objets à nommer (#64) : seulement quand la liste a changé, et au plus toutes les 10 min (pas à chaque synchro de 20 s).
        items = INVENTORY.unnamed()
        sig = hash(tuple((r["id"], r["qty"]) for r in items))
        if items and sig != getattr(self, "items_sig", None) and time.time() - getattr(self, "items_at", 0.0) >= ITEMS_EVERY:
            self.items_sig, self.items_at = sig, time.time()
        else:
            items = None
        if not gather and not kinah and not kills and not items:
            return None
        # Détail du jour vu par ce PC (page Récolte d'Aion 2 Builder, liée au compte : le site additionne tes PC).
        part = self.day_parts().get(game_day())
        detail = dict(part, client=self.client_id, cap=GATHER_CAP) if part else None
        return {"day": game_day(), "gather": gather, "kinah": kinah, "kills": kills, "client": f"pet-meter {VERSION}", "detail": detail,
                **({"items": items} if items else {})}

    def gather_today(self):
        """Récoltes du jour, remises à zéro au reset quotidien (07:00 UTC, 08:00 à Paris), comme dans le jeu."""
        today = game_day()
        if self.gather.get("day") != today:
            self.gather = {"day": today, "by": {}}
        return self.gather["by"]

    def gather_key(self):
        server = self.servers.get(self.char)
        return f"#{server}" if server else f"@{self.char or '?'}"

    def gather_entry(self):
        return self.gather_today().get(self.gather_key(), {"count": 0, "failed": 0, "items": {}, "chars": []})

    def item_name(self, code):
        """Nom d'une ressource récoltée (code = les 4 octets de l'objet, en hexadécimal) dans la langue du jeu, anglais à
        défaut ; None si le numéro n'est pas dans GATHER_ITEMS."""
        names = GATHER_ITEMS.get(int.from_bytes(bytes.fromhex(code), "little"))
        return names and names[{"fr": 0, "ru": 2}.get(self.lang.split("-")[0], 1)]

    def gather_slot(self):
        """Récoltes du jour du serveur en jeu (créées au besoin), avec le perso en jeu dans la liste des persos."""
        entry = self.gather_today().setdefault(self.gather_key(), {"count": 0, "failed": 0, "items": {}, "chars": []})
        if self.char and self.char not in entry["chars"]:
            entry["chars"].append(self.char)
        return entry

    def current_view(self):
        return self.view_mode if self.view_mode != "auto" else self.auto_view

    def kina_rate(self):
        """Kinah de monstres par heure sur la dernière demi-heure ; None s'il y en a trop peu pour le dire."""
        recent = [x for x in self.kina_times if time.time() - x[0] < 1800]
        if len(recent) < 5 or recent[-1][0] - recent[0][0] < 120:
            return None
        return sum(g for _, g in recent[1:]) / (recent[-1][0] - recent[0][0]) * 3600

    def gather_rate(self):
        """Récoltes par heure sur la dernière demi-heure ; None s'il y en a trop peu pour le dire."""
        recent = [t for t in self.gather_times if time.time() - t < 1800]
        if len(recent) < 10 or recent[-1] - recent[0] < 120:
            return None
        return (len(recent) - 1) / (recent[-1] - recent[0]) * 3600

    def pet_pace(self, mid, now=None):
        """Âmes par heure de ce familier depuis que tu le farmes sans pause de plus de 5 min ; None avant 3 butins et
        1 minute de farm, ou si le dernier butin date de plus de 5 min (tu fais autre chose)."""
        track = self.pace.get(mid) or []
        now = time.time() if now is None else now
        if len(track) < 3 or now - track[-1][0] > PACE_GAP:
            return None
        span = track[-1][0] - track[0][0]
        if span < 60:
            return None
        return sum(a for _, a in track[1:]) * 3600.0 / span

    def maxed_pet(self, genus, codes):
        """Familier du monstre tué juste avant des cristaux : d'abord un familier déjà connu au max,
        de la bonne espèce si on la connaît, en partant de la mort la plus récente."""
        want = CRYSTAL_GENUS.get(genus)
        candidates = [(pid, g) for code in codes for pid, g in self.npc_pets.get(code, [])]
        for ok in (lambda pid, g: self.levels.get(pid, 0) >= MAX_LEVEL and (want is None or g == want),
                   lambda pid, g: want is None or g == want):
            for pid, g in candidates:
                if ok(pid, g):
                    return pid
        return None

    def known_phrases(self):
        return [p for p, n in list(self.phrases.items()) if n >= PHRASE_CONFIRM]

    def add_points(self, mid, amount):
        lvl = self.levels.get(mid, 0)
        if lvl >= MAX_LEVEL:
            self.extra[mid] = self.extra.get(mid, 0) + amount
            return
        pts = self.points.get(mid, 0) + amount
        while lvl < MAX_LEVEL and pts >= REQ[lvl]:
            pts -= REQ[lvl]
            lvl += 1
        if lvl >= MAX_LEVEL and pts:
            self.extra[mid] = self.extra.get(mid, 0) + pts
            pts = 0
        self.levels[mid], self.points[mid] = lvl, pts

    def vote(self, mid, name, lang=None):
        """Имя прочитано в чате; lang - язык распознавания, т.е. язык клиента."""
        lang = (lang or self.lang).split("-")[0]
        names = self.names_by_lang.setdefault(lang, {})
        votes = self.votes_by_lang.setdefault(lang, {})
        if mid in names:
            return
        v = votes.setdefault(mid, {})
        v[name] = v.get(name, 0) + 1
        if v[name] >= NAME_CONFIRM and name not in names.values():
            names[mid] = name
            votes.pop(mid, None)

    def rename(self, mid, name):
        if name:
            self.names[mid] = name
        else:
            self.names.pop(mid, None)
        self.votes.pop(mid, None)

    def own_names(self):
        """Только имена, которых нет в базе: копию базы в прогресс не сохраняем,
        иначе обновлённая база перекрывалась бы старыми значениями."""
        return {lang: {mid: n for mid, n in names.items() if self.shared.get(lang, {}).get(mid) != n}
                for lang, names in self.names_by_lang.items()}

    def name(self, mid):
        """База (язык клиента) -> выученное из чата -> кандидат из чата "?" -> английское из базы -> ID."""
        if mid in self.names:
            return self.names[mid]
        v = self.votes.get(mid)
        if v:
            return max(v, key=v.get) + "?"
        return self.shared.get("en", {}).get(mid) or f"ID {mid}"

    def view(self, mid):
        """(уровень, очки, нужно или None если максимум, души сверх максимума)."""
        lvl = self.levels.get(mid, 0)
        pts = self.points.get(mid, 0)
        return lvl, pts, (REQ[lvl] if lvl < MAX_LEVEL else None), self.extra.get(mid, 0)


# ---------------------------------------------------------------- synchro Aion 2 Todo

# Réglages suivis entre tes PC par Aion 2 Todo (même affichage partout) : pas la position, la clé, la capture limitée (propre
# au réseau de chaque PC) ni ce que le jeu envoie.
SYNCED_SETTINGS = ("theme", "layout", "width", "show_list", "view_mode", "combat", "auto_hide", "hide_after", "show_kina",
                   "kina_show_chosen", "kina_cap", "detail_full", "gather_toast", "pet_toast", "ready_hint", "aggro_hint",
                   "farm_rates", "record_fights", "record_all_fights", "ui_lang", "game_lang", "auto_update", "hidden")
SETTINGS_EPOCH = "1970-01-01T00:00:00Z"


def utc_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def iso_time(s):
    """« 2026-11-05T00:41:00Z » (fractions de seconde admises) → secondes depuis 1970 ; 0 si illisible."""
    from datetime import datetime
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def anonymize(text, names):
    """Journal sans les noms des persos (les tiens et ceux vus autour) ni ton dossier ou ton nom Windows."""
    import re
    home = os.path.expanduser("~")
    if len(home) > 3:
        text = re.sub(re.escape(home), "%USERPROFILE%", text, flags=re.I)
    user = os.environ.get("USERNAME") or ""
    if len(user) >= 3:
        text = re.sub(r"\b" + re.escape(user) + r"\b", "<utilisateur>", text, flags=re.I)
    for i, n in enumerate(sorted({n for n in names if isinstance(n, str) and len(n) >= 2}, key=len, reverse=True), 1):
        text = re.sub(re.escape(n), f"<perso {i}>", text, flags=re.I)
    return text


def bug_report(tr, text):
    """Signalement : ta description, la version, Windows, Npcap, les réglages suivis et la fin du journal, anonymisé."""
    import platform
    try:
        with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
            tail = f.read()[-200_000:]
    except OSError:
        tail = ""
    names = {tr.char, *(tr.kina.get("chars") or {}), *(tr.kills.get("chars") or {})}
    for v in ((tr.gather or {}).get("by") or {}).values():
        names.update(v.get("chars") or [])
    with LIVE.lock:
        names.update(v[0] for v in LIVE.names.values() if v)
    names = {n.lstrip("@") for n in names if isinstance(n, str)}
    head = f"réglages : {json.dumps(tr.settings_dict(), ensure_ascii=False)}\ncapture limitée : {tr.capture_game_only}\n\n"
    return {"app": "pet-meter", "version": VERSION, "text": text.strip()[:4000], "log": anonymize(head + tail, names),
            "system": f"{platform.platform()} · Python {platform.python_version()} · Npcap {'oui' if npcap_installed() else 'non'}"}


def send_bug(report, key):
    """("sent", n°) une fois sur Aion 2 Todo ; sans clé ou sans réseau : ("saved", chemin) d'une copie sur ce PC."""
    import urllib.request
    if key:
        req = urllib.request.Request(BUG_URL, data=json.dumps(report).encode(), method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": f"AION2-pet-meter/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return "sent", json.loads(r.read() or b"{}").get("id") or "?"
        except Exception as e:
            log("signalement :", repr(e))
    folder = os.path.join(DATA_DIR, "rapports")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("bug-%Y%m%d-%H%M%S.json"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    return "saved", path


class Syncer:
    """Envoie l'état complet (niveaux + âmes de l'étape en cours) à Aion 2 Todo.

    Les envois sont regroupés : après un kill on attend quelques secondes, pour n'envoyer
    qu'une requête par série de kills. Tout se passe dans un thread : l'overlay ne bloque jamais.
    """
    DELAY = 4.0
    DAILY_DELAY = 20.0  # récoltes et Kinah du jour : un envoi toutes les 20 s au plus pendant que tu joues

    def __init__(self, tracker, on_status):
        self.tr, self.on_status = tracker, on_status
        self.due = None
        self.daily_due = None
        self.lock = threading.Lock()
        self.status = ("idle", None)  # ("ok", heure) / ("error", message) / ("nokey", None)
        self.on_settings = None  # (date, réglages) plus récents vus sur Aion 2 Todo → l'overlay les reprend
        self.settings_retry = None  # (réglages, heure) : envoi raté, refait plus tard
        threading.Thread(target=self._loop, daemon=True).start()

    def kick(self, now=False):
        with self.lock:
            self.due = time.time() + (0 if now else self.DELAY)

    def kick_daily(self):
        """Récoltes ou Kinah du jour changés : envoi groupé dans les 20 s (le premier changement fixe l'heure d'envoi)."""
        with self.lock:
            if self.daily_due is None:
                self.daily_due = time.time() + self.DAILY_DELAY

    def _loop(self):
        while True:
            time.sleep(0.5)
            with self.lock:
                daily = self.daily_due is not None and time.time() >= self.daily_due
                if daily:
                    self.daily_due = None
                pets = self.due is not None and time.time() >= self.due
                if pets:
                    self.due = None
            if daily:
                self._send_daily()
            if pets:
                self._send()
            outbox, self.tr.settings_outbox = self.tr.settings_outbox, None
            if not outbox and self.settings_retry and time.time() >= self.settings_retry[1]:
                outbox = self.settings_retry[0]  # hors ligne la dernière fois : on réessaie toutes les 2 min
            if outbox:
                self.settings_retry = None
                self._push_settings(outbox)

    def _push_settings(self, outbox):
        """Tes réglages changés ici vers Aion 2 Todo ; si ton autre PC en a de plus récents, ce sont eux qui reviennent."""
        import urllib.request
        key = (self.tr.sync_key or "").strip()
        if not key:
            return
        req = urllib.request.Request(SETTINGS_URL, data=json.dumps(outbox).encode(), method="PUT", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": f"AION2-pet-meter/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                kept = json.loads(r.read() or b"{}").get("kept")
        except Exception as e:
            log_rare("settings", "réglages :", repr(e))
            if getattr(e, "code", 500) >= 500:  # hors ligne ou site en panne ; une clé refusée ne se réessaie pas
                self.settings_retry = (outbox, time.time() + 120)
            return
        if kept and self.on_settings:
            self.pull_settings(self.on_settings)

    def pull_settings(self, on_done):
        """Réglages enregistrés sur Aion 2 Todo : on_done(date, réglages) dans ce thread (rien s'il n'y en a pas)."""
        def run():
            import urllib.request
            key = (self.tr.sync_key or "").strip()
            if not key:
                return
            req = urllib.request.Request(SETTINGS_URL, headers={"Authorization": f"Bearer {key}", "User-Agent": f"AION2-pet-meter/{VERSION}"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    d = json.loads(r.read() or b"{}")
            except Exception as e:
                log_rare("settings", "réglages :", repr(e))
                return
            if isinstance(d.get("settings"), dict) and d.get("updated"):
                on_done(d["updated"], d["settings"])
        threading.Thread(target=run, daemon=True).start()

    def _send(self):
        import urllib.request, urllib.error
        key = (self.tr.sync_key or "").strip()
        if not key:
            self._set(("nokey", None)); return
        if not self.tr.synced:  # ni collection du jeu ni collection du site : rien de fiable à envoyer
            self._set(("waiting", None))
            return
        body = json.dumps({
            "levels": {str(k): v for k, v in self.tr.levels.items()},
            "points": {str(k): v for k, v in self.tr.points.items()},
            "client": f"pet-meter {VERSION}",
        }).encode()
        req = urllib.request.Request(SYNC_URL, data=body, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {key}",
            "User-Agent": f"AION2-pet-meter/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()
            self._set(("ok", time.strftime("%H:%M")))  # réussite : rien au journal (une synchro toutes les quelques secondes)
        except urllib.error.HTTPError as e:
            log_rare(("sync", e.code), "sync http:", e.code)
            self._set(("error", "clé refusée" if e.code == 401 else f"erreur {e.code}"))
            if e.code >= 500 or e.code == 429:
                self.kick()  # on réessaiera plus tard
        except Exception as e:
            log_rare("sync", "sync:", repr(e))
            self._set(("error", "hors ligne"))
            self.kick()

    def _send_daily(self):
        """Récoltes et Kinah du jour vers Aion 2 Todo (tâches « Récolte — limite du jour » et « Kinah de monstres »). Un échec
        ne touche pas l'état de la synchro des familiers affiché dans le pied : on réessaie au prochain changement."""
        import urllib.request, urllib.error
        key = (self.tr.sync_key or "").strip()
        payload = self.tr.daily_payload()
        if not key or not payload:
            return
        req = urllib.request.Request(DAILY_URL, data=json.dumps(payload).encode(), method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": f"AION2-pet-meter/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()  # réussite : rien au journal (une synchro toutes les 20 s pendant le jeu)
        except urllib.error.HTTPError as e:
            log_rare(("daily", e.code), "synchro du jour http:", e.code)
        except Exception as e:
            log_rare("daily", "synchro du jour :", repr(e))

    def _set(self, st):
        self.status = st
        self.on_status(st)

    def pull(self, on_done):
        """Relit la collection enregistrée sur Aion 2 Todo (réinstallation, lancement avant d'entrer en jeu).
        on_done(levels, points) est appelé dans ce thread ; la collection du jeu la remplacera à l'entrée en jeu."""
        def run():
            import urllib.request, urllib.error
            key = (self.tr.sync_key or "").strip()
            if not key:
                return
            req = urllib.request.Request(SYNC_URL, headers={"Authorization": f"Bearer {key}", "User-Agent": f"AION2-pet-meter/{VERSION}"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    d = json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                log("pull http:", e.code)
                self._set(("error", "clé refusée" if e.code == 401 else f"erreur {e.code}"))
                return
            except Exception as e:
                log("pull:", repr(e))
                return
            levels, points = {}, {}
            for k, total in (d.get("souls") or {}).items():
                lvl, rest = 0, int(total)
                while lvl < MAX_LEVEL and rest >= REQ[lvl]:
                    rest -= REQ[lvl]; lvl += 1
                levels[int(k)], points[int(k)] = lvl, (0 if lvl >= MAX_LEVEL else rest)
            log("pull ok:", len(levels), "familiers")
            on_done(levels, points)
        threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- thèmes

# bg = fond, rim = bordures, accent = progression, gold = niveaux finis, rose = alerte,
# text = texte principal, mist = texte secondaire, done = familier au max (rien à gagner).
THEMES = {
    "abysse":    {"label": "Abysse (par défaut)", "bg": "#0F1A24", "rim": "#22374A", "accent": "#6FE0CF", "gold": "#E6C068",
                  "rose": "#E08A9A", "text": "#E8EEF2", "mist": "#7D8C99", "done": "#4CC38A"},
    "asmodien":  {"label": "Asmodien", "bg": "#1A0F1F", "rim": "#3B2240", "accent": "#C07AF0", "gold": "#E6A04A",
                  "rose": "#FF6B6B", "text": "#F0E6F2", "mist": "#8E7A93", "done": "#5BD68A"},
    "elyseen":   {"label": "Élyséen (clair)", "bg": "#F4EFE3", "rim": "#D8CBA8", "accent": "#1F7F92", "gold": "#A87508",
                  "rose": "#B53A52", "text": "#2A2418", "mist": "#6F6550", "done": "#1E8A4C"},
    "sobre":     {"label": "Sobre", "bg": "#18181B", "rim": "#303036", "accent": "#60A5FA", "gold": "#FBBF24",
                  "rose": "#F87171", "text": "#F4F4F5", "mist": "#8B8B93", "done": "#4ADE80"},
    "contraste": {"label": "Contraste élevé", "bg": "#000000", "rim": "#5A5A5A", "accent": "#00FFC8", "gold": "#FFD700",
                  "rose": "#FF4D6D", "text": "#FFFFFF", "mist": "#C8C8C8", "done": "#3CFF7A"},
}


# ---------------------------------------------------------------- mise à jour

def version_tuple(v):
    """"v0.2.1" -> (0, 2, 1) ; None si ce n'est pas une version publiée (ex. "dev-abc123")."""
    v = (v or "").strip().lstrip("vV")
    parts = v.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


UPDATE_EXE = os.path.join(APP_DIR, "aion2-pet-meter.new.exe")  # nouvelle version téléchargée, pas encore installée…
UPDATE_TAG = os.path.join(APP_DIR, "aion2-pet-meter.new.txt")  # … et son numéro, écrit une fois le téléchargement complet


def downloaded_version():
    """Numéro de la version téléchargée à côté de l'exe (UPDATE_EXE complet), None sans téléchargement fini."""
    try:
        with open(UPDATE_TAG, encoding="utf-8") as f:
            ver = f.read().strip()
    except OSError:
        return None
    return ver if version_tuple(ver) and os.path.exists(UPDATE_EXE) else None


def install_update(new):
    """Met l'exe new à la place de l'exe en cours, sans relancer ; True si c'est fait.

    Windows interdit de supprimer un exe en cours d'exécution mais autorise à le renommer :
    l'ancien devient .old (supprimé au prochain lancement), le nouveau prend sa place. Seulement depuis l'exe : lancé
    depuis le script, sys.executable est python.exe."""
    if not FROZEN:
        return False
    exe = sys.executable
    old = exe + ".old"
    try:
        if os.path.exists(old):
            os.remove(old)
        os.replace(exe, old)
        os.replace(new, exe)
    except OSError as e:
        log("update apply:", repr(e))
        try:
            if not os.path.exists(exe) and os.path.exists(old):
                os.replace(old, exe)  # on remet l'ancien en place
        except OSError as e2:
            log("update apply (retour à l'ancien) :", repr(e2))
        return False
    try:
        os.remove(UPDATE_TAG)
    except OSError:
        pass
    return True


def install_pending_update():
    """Mises à jour automatiques : une version téléchargée pendant une session précédente et pas encore installée (Pet
    Meter fermé sans passer par Quitter : PC éteint, fin de tâche… ou exe occupé en quittant) s'installe au lancement,
    avant l'ouverture de l'overlay, puis le Pet Meter se relance. True : la nouvelle version est lancée, celle-ci s'arrête.
    Un téléchargement sans numéro (d'une version d'avant cette option) est laissé : la vérification le refera."""
    if not FROZEN or not version_tuple(VERSION):
        return False
    ready = downloaded_version()
    if ready is None:
        return False
    if version_tuple(ready) <= version_tuple(VERSION):  # déjà installée, ou plus ancienne : rien à garder
        for path in (UPDATE_EXE, UPDATE_TAG):
            try:
                os.remove(path)
            except OSError:
                pass
        return False
    if not install_update(UPDATE_EXE):
        return False
    launch_detached(sys.executable)
    return True


class Updater:
    """Vérifie sur Aion 2 Todo s'il existe une version plus récente et la télécharge à côté de l'exe. Mises à jour
    automatiques (par défaut) : elle s'installe quand tu quittes le Pet Meter (sinon au lancement suivant, avant
    l'overlay), jamais pendant que tu joues ; sans elles, sur demande (pastille ou menu), l'exe est remplacé et le Pet
    Meter relancé."""
    CHECK_EVERY = 6 * 3600

    def __init__(self, on_status):
        self.on_status = on_status
        self.ready = None  # (version, chemin du nouvel exe) une fois téléchargé
        try:  # reste de la mise à jour précédente
            if FROZEN and os.path.exists(sys.executable + ".old"):
                os.remove(sys.executable + ".old")
        except OSError:
            pass
        if FROZEN and version_tuple(VERSION):
            threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                self._check()
            except Exception as e:
                log("update:", repr(e))
            time.sleep(self.CHECK_EVERY)

    def check_now(self):
        """Vérification demandée depuis le menu : le résultat s'affiche quelques secondes en bas de l'overlay."""
        def run():
            if not version_tuple(VERSION):
                self.on_status(("info", "update_fail")); return
            self.on_status(("info", "update_dl"))
            try:
                found = self._check()
            except Exception as e:
                log("update:", repr(e))
                self.on_status(("info", "update_fail")); return
            if not found:
                self.on_status(("info", "up_to_date"))
        threading.Thread(target=run, daemon=True).start()

    def _check(self):
        """True si une nouvelle version est prête (téléchargée), False si on est à jour."""
        import urllib.request
        base = SYNC_URL.rsplit("/api/", 1)[0]
        with urllib.request.urlopen(base + "/api/downloads/pet-meter", timeout=15) as r:
            info = json.loads(r.read() or b"{}")
        latest = info.get("version")
        if not info.get("available") or not version_tuple(latest) or version_tuple(latest) <= version_tuple(VERSION):
            return False
        target = UPDATE_EXE
        # Déjà téléchargée, pendant cette session ou une précédente (même numéro, même taille) : pas de nouveau téléchargement.
        if (self.ready and self.ready[0] == latest) or (downloaded_version() == latest and
                                                         os.path.getsize(target) == info.get("size", os.path.getsize(target))):
            self.ready = (latest, target)
            self.on_status(("ready", latest))
            return True
        log("update: téléchargement", latest)
        tmp = target + ".part"
        with urllib.request.urlopen(base + info["url"], timeout=120) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 16):
                f.write(chunk)
        if os.path.getsize(tmp) != info.get("size", os.path.getsize(tmp)):
            raise IOError("téléchargement incomplet")
        try:  # l'ancien numéro d'abord : il ne doit jamais désigner un autre exe que le sien
            os.remove(UPDATE_TAG)
        except OSError:
            pass
        os.replace(tmp, target)
        with open(UPDATE_TAG, "w", encoding="utf-8") as f:
            f.write(latest)
        self.ready = (latest, target)
        self.on_status(("ready", latest))
        return True

    def apply(self, relaunch=True):
        """Installe la version téléchargée (install_update). relaunch : relance le Pet Meter (pastille ou menu) ; sinon
        (mises à jour automatiques, en quittant) elle servira au prochain lancement."""
        if not self.ready or not install_update(self.ready[1]):
            return False
        self.ready = None
        if relaunch:
            launch_detached(sys.executable)
        return True


def launch_detached(exe):
    """Lance un exe PyInstaller comme un programme à part entière. Sans ça, il hérite de l'environnement de l'exe en
    cours (_PYI_*) : il réutilise son dossier temporaire _MEI…, que l'ancien ne peut plus supprimer en se fermant
    (« Failed to remove temporary directory ») et que le nouveau perd en cours de route."""
    import ctypes, subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_") and k != "_MEIPASS2"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        ctypes.windll.kernel32.SetDllDirectoryW(None)  # le dossier des DLL de l'ancien ne doit pas passer au nouveau
    except Exception:
        pass
    subprocess.Popen([exe], env=env, close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


# ---------------------------------------------------------------- имена из чата

def find_game_window():
    """Прямоугольник (l, t, r, b) самого большого видимого окна AION2.exe."""
    import ctypes
    from ctypes import wintypes
    import psutil
    pids = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "aion2.exe"}
    user32 = ctypes.windll.user32
    best = [None, 0]

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            r = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            area = (r.right - r.left) * (r.bottom - r.top)
            if area > best[1]:
                best[0], best[1] = (r.left, r.top, r.right, r.bottom), area
        return True

    user32.EnumWindows(cb, 0)
    return best[0]


def game_in_front():
    """Le jeu est la fenêtre active (relevé HdV automatique : rien n'est capturé quand tu es ailleurs)."""
    import ctypes
    from ctypes import wintypes
    import psutil
    user32 = ctypes.windll.user32
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    try:
        return psutil.Process(pid.value).name().lower() == "aion2.exe"
    except Exception:
        return False


def hide_from_capture(win):
    """La fenêtre n'apparaît plus sur les captures d'écran (WDA_EXCLUDEFROMCAPTURE, Windows 10 2004 et plus), mais reste
    visible à l'écran : la pastille du relevé HdV automatique ne masque pas le Marché sans clignoter. False si refusé."""
    try:
        import ctypes
        u32 = ctypes.windll.user32
        hwnd = u32.GetParent(win.winfo_id()) or win.winfo_id()
        return bool(u32.SetWindowDisplayAffinity(hwnd, 0x11))
    except Exception:
        return False


# Relevé HdV (⋯ → Outils) : touches proposées pour capturer (F9 par défaut) ; les captures attendent ici le temps d'être lues.
HDV_KEYS = {"F6": 0x75, "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B}
HDV_DIR = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), "AION2-pet-meter", "hdv")
BUILDER_DIR = os.path.join(os.environ.get("APPDATA", ""), "Aion2Builder")
AURAS_FILE = os.path.join(BUILDER_DIR, "auras.json")
AURA_MAX_GAP = 1.5   # un écart de plus de 1,5 × la recharge de la table : sort relancé en retard, pas une mesure de sa recharge
AURA_KEEP_GAPS = 60  # écarts gardés par sort pendant la session


class Auras:
    """Auras de recharge : les sorts choisis dans Aion 2 Builder (Compétences → Auras, %APPDATA%\\Aion2Builder\\auras.json, relu
    quand il change), la dernière utilisation de chacun de tes sorts et sa recharge apprise. Recharge d'un sort : celle de la
    table du Builder, ou moins si tes lancers le montrent (un écart bas parmi ceux vus entre deux utilisations, dans tes combats
    gardés et pendant la session : réductions de recharge comprises). Tout reste en mémoire : rien n'est écrit ni envoyé."""

    def __init__(self):
        self.lock = threading.Lock()
        self.mtime = None
        self.chars = {}   # perso -> réglages du Builder
        self.last = {}    # sort -> dernière utilisation (heure)
        self.gaps = {}    # sort -> écarts entre deux utilisations, cette session
        self.past = {}    # sort -> écarts relus dans les combats gardés du perso
        self.cds = {}     # (sort, recharge de la table) -> recharge retenue (vidé à chaque lancer)

    def reload(self):
        """Relit auras.json s'il a changé ; True dans ce cas."""
        try:
            m = os.path.getmtime(AURAS_FILE)
        except OSError:
            m = None
        if m == self.mtime:
            return False
        self.mtime, chars = m, {}
        if m is not None:
            try:
                with open(AURAS_FILE, encoding="utf-8") as f:
                    chars = json.load(f).get("chars") or {}
            except (OSError, ValueError, AttributeError) as e:
                log_rare("auras.json", "auras.json :", repr(e))
        self.chars = chars if isinstance(chars, dict) else {}
        return True

    def config(self, name):
        """Réglages du perso : {"skills": [(sort, nom, recharge de la table)], "size", "hide"} ; None si coupées ou vides."""
        c = self.chars.get(name) if name else None
        if not isinstance(c, dict) or not c.get("on"):
            return None
        skills = []
        for sk in c.get("skills") or []:
            try:
                cd = float(sk.get("cooldown") or 0)
                if cd > 0:
                    skills.append((int(sk["code"]), str(sk.get("name") or ""), cd))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        if not skills:
            return None
        return {"skills": skills[:12], "size": c.get("size") if c.get("size") in (32, 40, 48) else 40, "hide": bool(c.get("hideCooling"))}

    def switch(self, name):
        """Autre perso : ses recharges repartent de zéro et ses combats gardés sont relus (en arrière-plan)."""
        with self.lock:
            self.last, self.gaps, self.past, self.cds = {}, {}, {}, {}
        if name:
            threading.Thread(target=self._learn, args=(name,), daemon=True).start()

    def _learn(self, name):
        past = {}
        try:
            files = sorted(n for n in os.listdir(FIGHTS_DIR) if n.endswith(".json") and name in n)[-30:]
        except OSError:
            files = []
        for n in files:
            try:
                with open(os.path.join(FIGHTS_DIR, n), encoding="utf-8") as f:
                    fight = json.load(f)
                if fight.get("character") != name:
                    continue
                last = {}
                for t, code, _ in fight.get("casts") or []:
                    code = skill_base(int(code))
                    prev = last.get(code)
                    if prev is not None and t - prev < READY_SAME_USE:
                        continue
                    if prev is not None:
                        past.setdefault(code, []).append(t - prev)
                    last[code] = t
            except (OSError, ValueError, TypeError, KeyError):
                continue
        with self.lock:
            self.past, self.cds = past, {}

    def cast(self, code, now):
        """Un de tes lancers (fil de la capture) : une nouvelle utilisation si le même sort n'est pas parti dans la seconde."""
        with self.lock:
            prev = self.last.get(code)
            if prev is not None and now - prev < READY_SAME_USE:
                return
            if prev is not None:
                gaps = self.gaps.setdefault(code, [])
                gaps.append(now - prev)
                del gaps[:-AURA_KEEP_GAPS]
            self.last[code] = now
            self.cds = {}

    def _cooldown(self, code, table):
        key = (code, table)
        cd = self.cds.get(key)
        if cd is None:
            seen = sorted(g for g in self.gaps.get(code, []) + self.past.get(code, []) if READY_MIN_GAP * table <= g <= AURA_MAX_GAP * table)
            low = seen[len(seen) // 10] if len(seen) >= 5 else seen[0] if seen else table  # un écart bas, pas un écart isolé
            cd = self.cds[key] = min(table, low)
        return cd

    def state(self, skills, now):
        """[(sort, nom, secondes avant d'être prêt ; 0 : prêt)] pour les sorts suivis."""
        with self.lock:
            return [(code, name, 0.0 if self.last.get(code) is None else max(0.0, self.last[code] + self._cooldown(code, table) - now))
                    for code, name, table in skills]


AURAS = Auras()


def builder_exe():
    """(exe, marché) d'Aion 2 Builder sur ce PC, notés par lui-même à chaque lancement (v1.1.114 et plus,
    %APPDATA%\\Aion2Builder\\hdv-relay.json). Seul cet exe est lancé : un Builder plus ancien ne connaît pas le relevé et
    ouvrirait sa fenêtre."""
    try:
        with open(os.path.join(BUILDER_DIR, "hdv-relay.json"), encoding="utf-8") as f:
            relay = json.load(f)
    except (OSError, ValueError):
        return None, None
    exe = relay.get("exe")
    return (exe if exe and os.path.isfile(exe) else None), relay.get("label")


def repair_builder():
    """Aion 2 Builder jusqu'à la v1.1.127 : si sa mise à jour tombait au mauvais moment (le fichier téléchargé encore tenu
    par l'antivirus), l'ancien exe était rangé en « .ancien-….exe », le nouveau restait en « .nouveau.exe », et il n'y avait
    plus d'Aion2Builder.exe : son raccourci ne marchait plus. Au lancement, le Pet Meter le remet en place, par copie : la
    nouvelle version (vérifiée et essayée par le Builder avant ce moment-là), sinon la dernière remplacée. Rien d'autre."""
    exe = None
    try:
        with open(os.path.join(BUILDER_DIR, "hdv-relay.json"), encoding="utf-8") as f:
            exe = json.load(f).get("exe")
    except (OSError, ValueError):
        return
    if not exe or os.path.exists(exe):
        return
    folder, stem = os.path.dirname(exe), os.path.splitext(os.path.basename(exe))[0]
    try:
        names = os.listdir(folder)
    except OSError:
        return
    olds = sorted((n for n in names if n.startswith(stem + ".ancien-") and n.endswith(".exe")), reverse=True)
    for name in ([stem + ".nouveau.exe"] if stem + ".nouveau.exe" in names else []) + olds:
        try:
            import shutil
            shutil.copy2(os.path.join(folder, name), exe)
            log("Builder remis en place depuis", name)
            return
        except OSError as e:
            log("Builder remis en place :", repr(e))


class HdvHotkey:
    """Touche du relevé HdV : l'état de cette seule touche (GetAsyncKeyState), regardé 50 fois par seconde pendant le
    relevé seulement. Pas un hook clavier : rien d'autre de ce que tu tapes n'est vu, rien n'est envoyé au jeu. Un raccourci
    global (RegisterHotKey) ne suffit pas : le jeu au premier plan le bloque, la touche ne marchait que pastille active.
    Une capture par appui (touche gardée enfoncée : une seule)."""

    def __init__(self, vk, on_press):
        self.vk, self.on_press = vk, on_press
        self.stopped = threading.Event()

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
        return True

    def run(self):
        import ctypes
        state = ctypes.windll.user32.GetAsyncKeyState
        down = bool(state(self.vk) & 0x8000)  # déjà enfoncée au départ : attend qu'elle remonte
        while not self.stopped.wait(0.02):
            now = bool(state(self.vk) & 0x8000)
            if now and not down:
                self.on_press()
            down = now

    def stop(self):
        self.stopped.set()


class HdvSession:
    """Un relevé de l'hôtel des ventes. shoot() (fil de l'interface) capture la fenêtre du jeu ; un fil à part l'écrit
    dans HDV_DIR, la fait lire par Aion 2 Builder sans fenêtre (« --hdv-read » : la lecture de son écran Prix HdV) puis
    l'efface ; send() passe toutes les lignes au Builder (« --hdv-send »), qui note les objets connus et garde le reste à
    vérifier dans son écran. Les captures ne quittent pas ce PC : seuls les prix partent, par le Builder.
    Événements (via emit) : ("hdv", "busy", session, n), ("hdv", "read", session, n, lu), ("hdv", "sent", session, envoi),
    ("hdv", "nogame", session)."""

    def __init__(self, exe, emit):
        self.exe, self.emit = exe, emit
        self.jobs = queue.Queue()
        self.n = 0
        self.closed = False
        self.dir = os.path.join(HDV_DIR, time.strftime("%Y%m%d-%H%M%S"))
        self.thumb = None  # petite image de la dernière capture lue (mode automatique : une page déjà lue n'est pas relue)
        threading.Thread(target=self.work, daemon=True).start()

    def shoot(self, auto=False):
        """Capture la fenêtre du jeu et la met en lecture. Automatique : rien si l'écran n'a pas changé depuis la dernière
        capture (même page du Marché) ; False dans ce cas."""
        from PIL import ImageGrab
        rect = find_game_window()
        if not rect:
            if not auto:
                self.emit(("hdv", "nogame", self))
            return False
        img = ImageGrab.grab(bbox=rect, all_screens=True)
        if auto:
            from PIL import ImageChops, ImageStat
            thumb = img.convert("L").resize((96, 54))
            if self.thumb is not None and ImageStat.Stat(ImageChops.difference(thumb, self.thumb)).mean[0] < 1.5:
                return False
            self.thumb = thumb
        self.n += 1
        self.emit(("hdv", "busy", self, self.n))
        self.jobs.put(("read", self.n, (img, auto)))
        return True

    def send(self, lines):
        self.jobs.put(("send", 0, lines))

    def close(self):
        self.closed = True
        self.jobs.put(None)

    def builder(self, *args, timeout):
        import subprocess
        subprocess.run([self.exe, *args], timeout=timeout, check=False,
                       creationflags=0x08000000 | 0x00004000)  # sans fenêtre, priorité basse : le jeu passe avant
        with open(args[-1], encoding="utf-8") as f:
            return json.load(f)

    def work(self):
        import shutil
        try:
            os.makedirs(self.dir, exist_ok=True)
            while True:
                job = self.jobs.get()
                if job is None:
                    break
                kind, n, data = job
                if kind == "read":
                    if self.closed:
                        continue
                    png = os.path.join(self.dir, f"{n:03}.png")
                    data, auto = data
                    try:
                        data.save(png, compress_level=1)
                        read = self.builder("--hdv-read", png, png[:-4] + ".json", timeout=60)
                    except Exception as e:
                        log("relevé HdV, lecture :", repr(e))
                        read = {"problem": "error", "lines": []}
                    # Automatique : une capture sans le Marché est normale (rien gardé, rien au journal).
                    if not auto and not [x for x in read.get("lines") or [] if x.get("name") and x.get("price")]:
                        # Rien de lu : la dernière capture non lue reste sur ce PC (HDV_DIR\non-lue.png), pour comprendre pourquoi.
                        try:
                            shutil.copyfile(png, os.path.join(HDV_DIR, "non-lue.png"))
                            log("relevé HdV : capture non lue gardée dans", os.path.join(HDV_DIR, "non-lue.png"),
                                "· lecture du Builder", read.get("reader", 1))
                        except OSError:
                            pass
                    for p in (png, png[:-4] + ".json"):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                    self.emit(("hdv", "read", self, n, read))
                else:
                    lines_file = os.path.join(self.dir, "releve.json")
                    try:
                        with open(lines_file, "w", encoding="utf-8") as f:
                            json.dump(data, f, ensure_ascii=False)
                        sent = self.builder("--hdv-send", lines_file, os.path.join(self.dir, "envoi.json"), timeout=300)
                    except Exception as e:
                        log("relevé HdV, envoi :", repr(e))
                        sent = {"done": 0, "pending": len(data), "error": "Aion 2 Builder n'a pas répondu"}
                        self.keep_for_builder(data)
                    self.emit(("hdv", "sent", self, sent))
        except Exception as e:
            log("relevé HdV :", repr(e))
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    @staticmethod
    def keep_for_builder(lines):
        """Envoi impossible : les lignes rejoignent celles qui attendent dans l'écran Prix HdV du Builder (rien n'est perdu)."""
        path = os.path.join(BUILDER_DIR, "hdv-pending.json")
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, ValueError):
            old = []
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(old + lines, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log("relevé HdV, lignes gardées :", repr(e))


def ocr_languages():
    """Языки распознавания, установленные в Windows (зависят от языковых пакетов)."""
    try:
        from winrt.windows.media.ocr import OcrEngine
        return [l.language_tag for l in OcrEngine.available_recognizer_languages]
    except Exception as e:
        log("ocr langs:", repr(e))
        return ["ru", "en-US"]


def ui_language():
    import ctypes, locale
    tag = locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), "en_US")
    return tag.split("_")[0]


def norm_phrase(s):
    return " ".join(s.lower().split()).strip(" .,:;-—")


def similar(a, b):
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


class NameLearner:
    """После убийства монстра без имени читает чат игры (OCR Windows) и ищет
    самую нижнюю строку «Имя: <текст> xN», где N совпадает с полученными очками.

    Язык не важен: строка распознаётся всеми языками OCR, установленными в Windows,
    а <текст> сверяется с известными фразами. Если клиент на языке, фраза которого
    неизвестна, она выучивается: строка, найденная в PHRASE_CONFIRM убийствах,
    признаётся системной. Имя засчитывается, только если рядом не было других
    убийств, и считается точным после NAME_CONFIRM совпадений."""

    def __init__(self, emit, tracker):
        import re
        # «Имя: текст xN»; N распознаётся неустойчиво («xl», «х|»), поэтому необязателен
        self.line_re = re.compile(r"([^\[\]:;：]{2,40}?)\s*[:;：]\s*([^:;：]{3,60}?)(?:\s*[xхX×*]\s*(\S{1,4}))?\s*$")
        self.emit, self.tr = emit, tracker
        self.jobs = queue.Queue()
        self.gains = []  # (время, id) последних убийств
        # Langues de l'OCR de Windows : lues au premier familier sans nom (data/names.json les nomme presque tous), dans le
        # fil de l'OCR : winrt n'est chargé qu'alors (mémoire et lancement plus légers).
        self.langs = None
        threading.Thread(target=self.work, daemon=True).start()

    def on_gain(self, mid, amount):
        now = time.time()
        self.gains = [g for g in self.gains if now - g[0] < 5] + [(now, mid)]
        if mid not in self.tr.names:
            self.jobs.put((mid, amount, now))

    def ambiguous(self, mid, t):
        """Рядом были убийства других монстров - нельзя понять, чья строка в чате."""
        return any(abs(gt - t) < 1.5 and gm != mid for gt, gm in self.gains)

    def lang_order(self):
        ui = self.tr.game_lang or ui_language()
        first = [self.tr.ocr_lang] if self.tr.ocr_lang in self.langs and not self.tr.game_lang else []
        native = [l for l in self.langs if l.split("-")[0] == ui]
        return list(dict.fromkeys(first + native + self.langs))

    def work(self):
        while True:
            mid, amount, t = self.jobs.get()
            if mid in self.tr.names:
                continue  # имя выучено, пока задание ждало в очереди
            if self.langs is None:
                self.langs = ocr_languages()
            for attempt, delay in enumerate((0.6, 1.6)):
                time.sleep(max(0, t + delay - time.time()))
                if self.ambiguous(mid, t):
                    log(f"ocr {mid}: рядом убийства других монстров, пропуск")
                    break
                try:
                    found = self.read_chat(amount, debug=attempt == 1)
                except Exception as e:
                    log("ocr:", repr(e))
                    break
                if not found:
                    continue
                name, phrase, lang, known = found
                if known:
                    if lang != self.tr.ocr_lang:
                        self.emit(("ocr_lang", lang))
                    self.emit(("vote", mid, name, lang))
                else:
                    self.emit(("phrase", phrase))
                break

    def read_chat(self, amount, debug=False):
        """(имя, фраза, язык, фраза_известна) для самой свежей подходящей строки."""
        from PIL import ImageGrab
        import winocr
        rect = find_game_window()
        if not rect:
            if debug:
                log("ocr: окно игры не найдено (свёрнуто?)")
            return None
        img = ImageGrab.grab(bbox=rect, all_screens=True)
        known = self.tr.known_phrases()
        guess, seen = None, 0
        for lang in self.lang_order():
            found = []
            for line in winocr.recognize_pil_sync(img, lang).get("lines", []):
                m = self.line_re.search(line["text"])
                if not m:
                    continue
                seen += 1
                n = m.group(3)
                if n and n.isdigit() and int(n) != amount:
                    continue
                y = line["words"][0]["bounding_rect"]["y"] if line.get("words") else 0
                name = " ".join(m.group(1).split()).strip(" -—.,")
                if name:
                    found.append((y, name, norm_phrase(m.group(2)), bool(n and n.isdigit())))
            hits = [f for f in found if any(similar(f[2], p) for p in known)]
            if hits:
                _, name, phrase, _ = max(hits)  # самая нижняя строка чата - самая свежая
                return name, phrase, lang, True
            # незнакомую фразу учим только по строкам с распознанным количеством
            learn = [f for f in found if f[3]]
            if learn and guess is None:
                _, name, phrase, _ = max(learn)
                guess = (name, phrase, lang, False)
        if not guess and debug:
            log(f"ocr: строка «Имя: … очки духа» не найдена (строк вида «A: B» на экране: {seen}); "
                "чат открыт? снимок: aion2_pet_tracker_ocr_miss.jpg")
            try:
                img.convert("RGB").save(os.path.join(DATA_DIR, "aion2_pet_tracker_ocr_miss.jpg"), quality=80)
            except Exception:
                pass
        return guess


# ---------------------------------------------------------------- захват

SNIFF_FILTER = "tcp and not port 443 and not port 80"  # filtre de capture habituel : tout le TCP sauf le web
NARROW_MAX_TERMS = 24  # capture limitée : au-delà de 24 serveurs et ports retenus, le filtre repart des connexions en cours
# Couches de scapy chargées : Ethernet et boucle locale (l2), IPv4 / TCP et les adaptateurs de VPN sans Ethernet (inet,
# DLT_RAW) : tout ce qu'il faut pour lire le TCP du jeu. scapy.all en charge sinon 53 (Bluetooth, DNS, SMB, TLS, X.509,
# ZigBee…) : de la mémoire et du temps de lancement pour rien. (IPv6 n'était déjà pas lu : on_packet ne lit que IP.)
SCAPY_LAYERS = ["l2", "inet"]


def load_scapy():
    """scapy, limité aux couches SCAPY_LAYERS (conf.load_layers, lu par scapy.layers.all à l'import de scapy.all)."""
    from scapy.config import conf
    conf.load_layers = list(SCAPY_LAYERS)
    import scapy.all  # noqa: F401


def run_sniffer(on_event, game_only=False):
    """Lit le trafic du jeu (du serveur vers toi) et le passe au décodeur. game_only (option « essai » du menu Outils,
    coupée par défaut, prise au lancement) : le filtre de capture ne garde que les serveurs du jeu (voir narrow_capture)."""
    import psutil
    load_scapy()
    from scapy.all import sniff, conf, IP, TCP, Raw

    game_ports = set()
    game_conns = {"v": frozenset()}  # (adresse, port distant) des connexions lues du jeu, pour la capture limitée
    conns_changed = threading.Event()
    seen_conns = []

    def refresh():
        while True:
            try:
                pids = {p.pid for p in psutil.process_iter(["name"])
                        if (p.info["name"] or "").lower() == "aion2.exe"}
                ports = set()
                servers = set()
                conns = []
                for c in psutil.net_connections(kind="tcp"):
                    if c.pid in pids and c.raddr and not c.raddr[0].startswith("127."):
                        read = c.raddr[1] not in (80, 443)
                        if read:
                            ports.add(c.laddr[1])
                            servers.add((c.raddr[0], c.raddr[1]))
                        conns.append([c.raddr[1], read, c.status])
                # Ajout puis retrait : un port toujours ouvert ne manque jamais, même un instant, au fil de capture.
                game_ports.update(ports); game_ports.intersection_update(ports)
                if game_only and servers != game_conns["v"]:
                    game_conns["v"] = frozenset(servers)
                    conns_changed.set()
                on_event(("conn", bool(ports)))
                if RECORDER.active:  # diagnostic seulement : rien en temps normal
                    conns.sort(key=str)
                    if conns != seen_conns:
                        seen_conns[:] = conns
                        RECORDER.conns(conns)
                elif seen_conns:
                    seen_conns.clear()
            except Exception as e:
                log_rare("psutil", "psutil:", e)
            time.sleep(2)

    threading.Thread(target=refresh, daemon=True).start()
    dec = Decoder(on_event)

    def on_packet(p):
        if Raw in p and TCP in p and p[TCP].dport in game_ports:
            dec.segment((p[IP].src, p[TCP].sport, p[TCP].dport), p[TCP].seq, bytes(p[Raw].load))

    ifaces = [i.network_name for i in conf.ifaces.values() if i.ip and not i.ip.startswith("127.")]
    if game_only:
        narrow_capture(ifaces, on_packet, game_conns, conns_changed)
    else:
        sniff(iface=ifaces, filter=SNIFF_FILTER, prn=on_packet, store=False)


def narrow_capture(ifaces, on_packet, game_conns, conns_changed):
    """Capture limitée aux connexions du jeu (option « essai ») : le filtre ne garde que le TCP venant des serveurs du jeu
    (adresse ou port distant déjà vus), au lieu de tout le TCP hors web : moins de paquets à lire pendant un
    téléchargement ou un stream. Pas de capteur tant que le jeu n'est pas connecté. Le filtre ne change que quand une
    connexion du jeu n'est plus couverte (nouveau serveur sur un nouveau port), et sans trou : le nouveau capteur démarre
    avant l'arrêt de l'ancien ; ses paquets sont mis de côté jusqu'à ce que l'ancien ait livré au moins jusqu'au premier
    d'entre eux (3 s au plus), puis passés au décodeur après l'arrêt de l'ancien. Un segment reçu deux fois est sans
    effet : Stream saute ce qu'il a déjà lu et ne garde qu'un exemplaire de ce qu'il attend."""
    from scapy.all import AsyncSniffer
    lock = threading.Lock()  # deux capteurs pendant un relais : le décodeur ne reçoit qu'un paquet à la fois

    def deliver(box, p):  # sous verrou
        box["last"] = p.time
        try:
            on_packet(p)
        except Exception as e:  # une erreur remontée à scapy lui ferait fermer l'interface
            log_rare("narrow-packet", "capture limitée :", repr(e))

    def halt(s):
        try:
            s.stop(join=False)
        except Exception:
            pass
        if s.thread is not None:
            s.thread.join(5)

    def start(hosts, ports):
        """Un capteur sur ces serveurs ; ses paquets restent de côté (held) tant que le relais n'est pas fini."""
        box = {"held": [], "direct": False, "last": 0.0, "dead": False}
        started = threading.Event()

        def prn(p):
            with lock:
                if box["direct"]:
                    deliver(box, p)
                elif not box["dead"] and len(box["held"]) < 50_000:
                    box["held"].append(p)
        terms = [f"src host {h}" for h in sorted(hosts)] + [f"src port {n}" for n in sorted(ports)]
        s = AsyncSniffer(iface=ifaces, filter=f"{SNIFF_FILTER} and ({' or '.join(terms)})", prn=prn, store=False,
                         started_callback=started.set)
        s.start()
        until = time.time() + 15
        while not started.wait(0.1):
            if not s.thread.is_alive() or time.time() > until:
                box["dead"] = True  # s'il démarre quand même plus tard, il ne garde rien
                halt(s)
                raise OSError(f"capteur non démarré : {s.exception!r}")
        return s, box

    cur = None              # (capteur, sa boîte)
    hosts, ports = set(), set()  # ce que couvre le filtre en cours
    failed = None           # filtre qui n'a pas pu démarrer : pas de nouvel essai tant que les connexions n'ont pas changé
    while True:
        conns_changed.wait(2)
        conns_changed.clear()
        conns = game_conns["v"]
        if cur is not None and not cur[0].thread.is_alive():  # capteur arrêté (interface disparue…) : on repart de zéro
            log_rare("narrow-dead", "capture limitée : capteur arrêté", repr(cur[0].exception))
            cur, hosts, ports, failed = None, set(), set(), None
        missing = [(h, n) for h, n in conns if h not in hosts and n not in ports]
        if not missing:
            continue
        new_hosts = hosts | {h for h, _ in missing if ":" not in h}  # IPv4 seulement (le port couvre le reste)
        new_ports = ports | {n for _, n in missing}
        if len(new_hosts) + len(new_ports) > NARROW_MAX_TERMS:
            new_hosts, new_ports = {h for h, _ in conns if ":" not in h}, {n for _, n in conns}
        if failed == (new_hosts, new_ports):
            continue
        try:
            new = start(new_hosts, new_ports)
        except Exception as e:
            if cur is None:  # pas de capture du tout : le problème s'affiche comme avant
                raise
            failed = (new_hosts, new_ports)
            log_rare("narrow-start", "capture limitée :", repr(e))
            continue
        if cur is not None:
            old, old_box = cur
            # L'ancien capteur lit encore une connexion en cours : on attend qu'il ait livré au moins jusqu'au premier paquet
            # du nouveau, pour qu'à eux deux rien ne manque.
            if any(h in hosts or n in ports for h, n in conns):
                until = time.time() + 3
                while time.time() < until:
                    held = new[1]["held"]
                    if held and old_box["last"] >= held[0].time:
                        break
                    time.sleep(0.05)
            halt(old)
        with lock:
            for p in new[1]["held"]:
                deliver(new[1], p)
            new[1]["held"] = []
            new[1]["direct"] = True
        cur, hosts, ports, failed = new, new_hosts, new_ports, None


def replay_fights(path, me=None):
    """Diagnostic : les combats d'un enregistrement perception-*.jsonl.gz, écrits dans le dossier des combats.
    --me <entité> impose « toi » (sinon : les stats 4a 36 de l'enregistrement)."""
    import gzip
    dec = Decoder(lambda ev: print("combat :", ev[1], "s,", ev[2], "DPS") if ev[0] == "fight" else None)
    if me:
        FIGHTS.set_me(int(me))
        FIGHTS.pinned = True
    with gzip.open(path, "rt", encoding="utf-8") as f:
        head = json.loads(f.readline())
        base = time.mktime(time.strptime(head["start"], "%Y-%m-%d %H:%M:%S")) if "start" in head else time.time()
        last = base
        for line in f:
            r = json.loads(line)
            if "op" in r:
                last = base + r["t"]
                dec.handle(bytes.fromhex(r["op"]), bytes.fromhex(r["p"]), last)
    FIGHTS.tick(last + FIGHT_GAP + 1)
    print("toi :", FIGHTS.me, "| dossier :", FIGHTS_DIR, "| dernier :", FIGHTS.last_path)


def replay(path):
    t = Tracker.__new__(Tracker)
    t.levels, t.points, t.extra = {}, {}, {}
    t.shared = load_shared_names()
    t.names_by_lang, t.votes_by_lang = {l: dict(m) for l, m in t.shared.items()}, {}
    t.ocr_lang, t.game_lang = None, "ru"
    t.recent, t.hidden, t.synced = [], set(), None
    t.npc_pets = load_npc_pets()

    def emit(ev):
        if ev[0] == "state":
            print(f"STATE: уровней {len(ev[1])}, очков {len(ev[2])}")
        else:
            print("GAIN:", ev[1:])
        t.on_event(ev)

    dec = Decoder(emit)
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r.get("d") == "S":
            dec.segment(r["conn"], r["seq"], bytes.fromhex(r["data"]))
    for mid in t.recent:
        lvl, pts, need, extra = t.view(mid)
        print(f"{t.name(mid)}: ур.{lvl} " + (f"{pts}/{need}" if need else f"МАКС +{extra}"))


# ---------------------------------------------------------------- оверлей

TEXT = {
    "fr": {
        "left_to": "encore {n} {to}",
        "to": ["pour le débloquer", "pour le niveau 2", "pour le niveau 3"],
        "max": "MAX", "all_open": "tous les niveaux débloqués",
        "over_max": "+{n} au-delà du max — inutile de le farmer",
        "no_data": "En attente du jeu", "no_data_hint": "Reconnecte ton perso (retour à la sélection) pour charger ta collection",
        "empty": "Tue un monstre", "empty_hint": "Sa progression s'affichera ici",
        "online": "en jeu", "offline": "jeu introuvable", "synced": "données {t}", "unsynced": "pas de données",
        "rename": "Renommer…", "rename_title": "Nom du familier", "hide": "Retirer de la liste",
        "clear": "Vider la liste", "opacity": "Opacité", "quit": "Quitter",
        "to_tray": "Réduire dans la barre des tâches", "show_overlay": "Afficher l'overlay", "hide_overlay": "Masquer l'overlay",
        "auto": "Comme le système", "detect": "Détecter dans le chat",
        "npcap_title": "Npcap est nécessaire",
        "npcap_hint": "Le Pet Meter lit le trafic du jeu grâce au pilote gratuit Npcap. Installe-le depuis le site officiel, puis relance le Pet Meter.",
        "download": "Télécharger",
        "changed_title": "Le jeu a changé ses messages",
        "changed_hint": "Depuis sa dernière mise à jour, le jeu envoie des messages que le Pet Meter ne reconnaît plus : les compteurs restent à zéro. Un correctif est en préparation (le Pet Meter se met à jour tout seul). Ton jeu n'est pas touché.",
        "auto_report": "Signalement automatique si le jeu change",
        "sniff_title": "La lecture n'a pas démarré",
        "sniff_hint": "Lance le Pet Meter en administrateur. Sinon, réinstalle Npcap en décochant « Restrict Npcap driver's access to Administrators only ».",
        "sync_key": "Clé de synchro Aion 2 Todo…", "sync_now": "Synchroniser maintenant",
        "sync_key_title": "Clé de synchro",
        "sync_key_prompt": "Colle ta clé (site Aion 2 Todo > onglet Familiers > Pet Meter > Créer ma clé) :",
        "sync_ok": "synchro {t}", "sync_waiting": "entre en jeu pour synchroniser",
        "site_data": "collection du site ({t})", "sync_err": "synchro : {m}", "sync_nokey": "pas de clé (menu ⋯)",
        "open_site": "Ouvrir Aion 2 Todo",
        "theme": "Thème",
        "layout": "Affichage",
        "layout_rings": "Cercle", "layout_bar": "Barre (sans cercle)", "layout_mini": "Une ligne (minimal)",
        "layout_list": "Liste des derniers monstres", "layout_width": "Largeur {n} px",
        "layout_gather_toast": "Récolte : petit message en bas à droite (sans ouvrir l'overlay)",
        "layout_pet_toast": "Familiers : petit message en bas à droite (cumulé pendant que tu farmes)",
        "hdv_start": "Relevé HdV (touche {k})", "hdv_stop": "Arrêter le relevé HdV", "hdv_key": "Touche du relevé HdV",
        "hdv_title": "Relevé HdV · {k}", "hdv_shots": "{n} captures", "hdv_shots_1": "{n} capture", "hdv_prices": "{n} prix", "hdv_prices_1": "{n} prix",
        "hdv_hint": "Ouvre le Marché, puis {k} à chaque page", "hdv_auto": "Relevé HdV : capture automatique",
        "hdv_hint_auto": "Parcours le Marché : chaque page est lue toute seule", "hdv_waiting": "En attente du Marché (jeu au premier plan)…",
        "hdv_autosend": "Marché fermé : envoi des prix…", "hdv_idle": "Rien vu du Marché depuis 10 min : relevé arrêté", "hdv_reading": "Lecture de la capture {n}…",
        "hdv_read": "✓ {names} · {p}", "hdv_dup": "Capture {n} : déjà lue", "hdv_titles": "Capture {n} : titres des colonnes pas vus, refais-la",
        "hdv_empty": "Capture {n} : aucun prix lu · image gardée : AION2-pet-meter\\hdv\\non-lue.png", "hdv_error": "Capture {n} : lecture impossible",
        "hdv_old": "Capture {n} : relance Aion 2 Builder (sa mise à jour lit l'équipement du Marché)", "hdv_nogame": "Fenêtre du jeu introuvable",
        "hdv_send": "Envoyer", "hdv_market": "marché : {m}", "hdv_market_none": "marché choisi dans le Builder",
        "hdv_wait": "Envoi après la dernière lecture…", "hdv_sending": "Envoi… (le site peut mettre une minute à se réveiller)",
        "hdv_sent": "✓ Noté sur {m} : {p}", "hdv_sent_pending": " · {n} à vérifier dans le Builder", "hdv_failed": "✕ {e} : tout attend dans le Builder",
        "hdv_nothing": "Rien à envoyer", "hdv_confirm": "Encore ✕ pour tout jeter ({p})",
        "hdv_no_builder": "Relevé HdV : ouvre Aion 2 Builder une fois sur ce PC (version 1.1.114 ou plus)",
        "toast_gather_ok": "✓ Récolte réussie · +{q}", "toast_gather_better": "✓ Récolte supérieure · +{q}", "toast_gather_fail": "✕ Récolte ratée", "toast_gather_count": "{n} / {cap} aujourd'hui",
        "toast_gather_item": "✓ {item} ×{q}", "toast_gather_up": "Rang supérieur · ", "toast_gather_eta": " · plafond vers {t}",
        "toast_pet_gain": "✦ {name} +{q}", "toast_pet_up": "Niveau {n} atteint !", "toast_pet_left": "≈ {n} monstres",
        "toast_pet_run": "Série : {k} monstres · {pets} · +{q} âmes", "toast_pet_pets": "{n} familiers", "toast_pet_pets_1": "{n} familier",
        "gather_items": "RESSOURCES DU JOUR", "gather_more": "+ {n} autres ressources", "gather_more_1": "+ {n} autre ressource",
        "item_unknown": "objet {id}",
        "check_update": "Vérifier les mises à jour",
        "up_to_date": "à jour ({v})", "update_dl": "téléchargement de la mise à jour…", "update_fail": "mise à jour impossible",
        "lvl_short": "niv. {n}",
        "maxed_banner": "AU MAX — inutile de le farmer",
        "maxed_short": "AU MAX",
        "skip_hint": "inutile de le farmer",
        "pace_line": "{rate} âmes/h · ≈ {eta}", "eta_min": "{n} min", "eta_h": "{h} h {m:02d}",
        "tip_pace": "Ton rythme sur ce familier depuis que tu le farmes sans pause de plus de 5 minutes, et le temps qu'il reste à ce rythme pour son niveau suivant.",
        "next_pet": "→ {name} · {zone}", "next_pet_same": "→ {name} · même zone",
        "tip_next_pet": "Suggestion : un familier pas encore au niveau 3 dont le monstre est dans la même zone, sinon sur la même carte (base des familiers de MetaBot.GG, lue sur Aion 2 Todo).",
        "over_max_short": "+{n} âmes perdues au-delà du max",
        "update_ready": "v{v} prête — clic pour mettre à jour",
        "update_menu": "Mettre à jour vers {v}",
        "update_none": "Version {v}",
        "kina": "Kinah du jour", "kina_full": "plafond atteint", "kina_left": "encore {n} possibles", "kina_wait": "Kinah liés depuis le 18/11 : compteur en attente", "kina_menu": "Kinah du jour",
        "hide_menu": "Masquage auto", "hide_on": "Se cacher sans butin de familier (revient au survol)", "hide_after": "Après {n} s sans butin",
        "kina_show": "Afficher", "kina_cap": "Plafond : {n}", "kina_reset": "Remettre à zéro (aujourd'hui)",
        "tab_pets": "FAMILIERS", "tab_gather": "RÉCOLTE", "view_auto": "AUTO", "view_locked": "FIXÉE",
        "gather_title": "Récoltes du jour", "gather_full_title": "Plafond atteint", "gather_line": "Récolte du jour",
        "gather_left": "{n} restantes · remise à zéro à {t}", "gather_eta": " · au rythme actuel, plafond vers {t}",
        "gather_near": "Plus que {n} récoltes aujourd'hui (ratées comprises)",
        "gather_blocked": "Récolte bloquée jusqu'à {t} (dans {d}) : place aux familiers",
        "gather_failed": " · dont {n} ratées",
        "gather_servers": "PAR SERVEUR (LIMITE COMMUNE AUX PERSOS)", "gather_chars": "PAR PERSO", "pet_line": "Familier",
        "tab_combat": "COMBAT", "combat_boss": "Boss", "combat_dummy": "Mannequin", "combat_done": "Combat terminé",
        "combat_none": "Pas de combat en cours", "combat_none_hint": "Le tableau s'ouvre dès que tu frappes un boss ou le mannequin.",
        "combat_sub": "{total} · {dps}/s", "c_power": "Puissance de combat (après le nom)",
        "combat_gone": "Plus de combat en cours pour ce joueur.", "you": "toi", "player": "Joueur",
        "p_damage": "Dégâts", "p_dps": "DPS", "p_share": "Part", "p_hits": "Coups", "p_crit": "Critique", "p_time": "Durée", "p_power": "puissance",
        "p_skill": "Sort", "p_max": "Max", "p_unknown": "Sort inconnu", "p_back": "De dos", "p_casts": "Util.", "p_avg": "Moy.", "p_perfect": "Parfait", "p_powerful": "Puissant", "p_multi": "Multiples",
        "p_crit_s": "Crit.", "p_perfect_s": "Parf.", "p_powerful_s": "Puiss.", "p_multi_s": "Multi",
        "hist_title": "HISTORIQUE DES COMBATS", "hist_menu": "Historique des combats", "hist_back": "← tous les combats",
        "hist_empty": "Aucun combat gardé pour l'instant : chaque combat de boss, de mannequin ou de groupe s'ajoute ici quand il se termine.",
        "hist_players": "{n} joueurs", "hist_hint": "clic sur un combat : son tableau ; clic sur un joueur : son détail", "hist_icon": "≡ historique", "p_summons": "Invocations", "p_max_hit": "Coup max",
        "hist_players_1": "{n} joueur", "gather_failed_1": " · dont {n} ratée", "over_max_short_1": "+{n} âme perdue au-delà du max",
        "tips_hint": "Astuce : survole ce qui est souligné en pointillés pour une explication.",
        "tip_ring": "Niveau du familier (0 à 3). Les anneaux se remplissent avec ses âmes : 5 pour le niveau 1, 25 pour le 2, 75 pour le 3.",
        "tip_points": "Âmes du niveau en cours / âmes qu'il faut pour passer au suivant.",
        "tip_pips": "Les 3 niveaux du familier : pastille pleine = niveau atteint, cerclée = en cours. À droite : âmes du niveau en cours / âmes qu'il faut.",
        "tip_maxed": "Familier au niveau 3 : inutile de farmer ce monstre. Le jeu donne des cristaux d'espèce à la place des âmes ; +N = âmes reçues au-delà du max, perdues.",
        "tip_bar": "3 segments = les niveaux 1, 2 et 3 (5, 25 et 75 âmes).",
        "tip_kina": "Kinah gagnés sur les monstres depuis la remise à zéro (08:00, heure de Paris), face au plafond du jour. Ni les ventes ni les quêtes, et seulement pendant que le Pet Meter tourne. ⋯ → Kinah du jour pour le plafond.",
        "tip_gather_line": "Récoltes du jour sur ce serveur face à la limite de 1 000. Onglet Récolte pour le détail.",
        "tip_view_auto": "AUTO : la vue suit ce que tu fais (familiers, combat de boss, récolte). Clic sur un onglet : la vue reste fixée dessus.",
        "tip_view_locked": "FIXÉE : la vue ne change plus toute seule. Clic ici : retour en AUTO.",
        "tip_footer": "En jeu : le Pet Meter lit le trafic du jeu (« jeu introuvable » : lance le jeu ; vérifie Npcap). Synchro : dernier envoi de ta collection à Aion 2 Todo. « pas de clé » : ⋯ → Aion 2 Todo → Clé de synchro.",
        "tip_menu": "Menu : affichage, combat, langue, Aion 2 Todo, outils, mises à jour.",
        "tip_gather_count": "Compteur du jeu : récoltes commencées aujourd'hui sur ce serveur (tous tes persos), ratées comprises. Lu à l'entrée en jeu, puis à chaque récolte.",
        "tip_gather_sub": "Remise à zéro à 08:00 (heure de Paris). L'heure du plafond suppose ton rythme des 30 dernières minutes. Les ratées sont celles vues par le Pet Meter depuis son lancement.",
        "tip_hist_link": "Les 50 derniers combats finis (boss, mannequin, groupe), avec le détail de chaque joueur.",
        "tip_combat_total": "Dégâts de tout le groupe sur ta cible, puis le DPS du groupe.",
        "c_lbl_damage": "DÉGÂTS", "c_lbl_dps": "DPS", "c_lbl_share_boss": "% PV", "c_lbl_share_group": "PART", "c_lbl_player": "JOUEUR · PUISSANCE",
        "tip_col_damage": "Dégâts totaux de chaque joueur sur ta cible (ses invocations comprises).",
        "tip_col_dps": "DPS : dégâts ÷ durée du combat.",
        "tip_col_share_boss": "Part des PV max du boss ({hp} PV), comme NotMeter réglé sur « BossMaxHp ». ⋯ → Combat pour afficher la part du groupe à la place.",
        "tip_col_share_group": "Part des dégâts du groupe (100 % au total). ⋯ → Combat pour afficher le % des PV du boss à la place.",
        "tip_stale": "Plus de coup sur la cible depuis {n} s : sorti de portée, mort ou occupé ailleurs. Ses chiffres n'avancent plus.",
        "tip_col_player": "Les joueurs qui frappent ta cible, toi toujours visible. En cyan, leur puissance de combat, lue quand ils apparaissent près de toi. Clic sur une ligne : le détail de ses sorts.",
        "p_share_boss": "PV du boss", "tip_close": "Fermer (Échap)",
        "tip_rates": "De dos {back} · parfaits {perfect} · puissants {powerful} · multiples {multi}",
        "tip_k_damage": "Dégâts totaux sur la cible.", "tip_k_crit": "Part de ses coups critiques.", "tip_k_back": "Part de ses coups portés de dos.",
        "tip_k_perfect": "Part de ses coups marqués « coup parfait » par le jeu.", "tip_k_powerful": "Part de ses coups marqués « coup puissant » par le jeu.",
        "tip_k_multi": "Part de ses coups marqués « coups multiples » par le jeu.", "tip_k_max": "Son plus gros coup du combat.",
        "tip_k_time": "Durée du combat : du premier au dernier coup sur la cible.",
        "tip_c_hits": "Nombre de coups.", "tip_c_casts": "Utilisations : nombre de lancers du sort (un lancer peut porter plusieurs coups).",
        "tip_c_share": "Part de ses dégâts faite par ce sort.", "tip_c_avg": "Dégâts moyens d'un coup.", "tip_c_max": "Plus gros coup de ce sort.",
        "tip_c_skill": "Ses sorts, du plus au moins de dégâts. Survole un sort pour tout son détail.",
        "p_more": "+ colonnes", "p_less": "− colonnes", "tip_more": "Afficher ou cacher : utilisations, de dos, parfaits, puissants, multiples, moyenne.",
        "p_summons_tip": "Coups de ses invocations avec leurs propres sorts.",
        "tip_unknown": "Absent de la liste officielle des sorts (souvent un enchaînement) : son nom n'est pas connu.",
        "tip_skill": "{name}\n{hits} coups · {casts} utilisations · {damage} dégâts\ncritique {crit} · de dos {back} · parfaits {perfect} · puissants {powerful} · multiples {multi}\nmoyenne {avg} · max {max}",
        "hist_dps": "TON DPS", "tip_hist_dps": "Ton DPS sur ce combat (celui du 1er si tu n'y étais pas).",
        "menu_lang": "Langue / Language", "menu_lang_ui": "Interface", "menu_lang_game": "Langue du jeu (noms des familiers)",
        "menu_todo": "Aion 2 Todo", "menu_tools": "Outils", "menu_updates": "Mises à jour",
        "combat_menu": "Combat", "c_damage": "Dégâts totaux", "c_dps": "DPS", "c_share": "Contribution", "c_basis_group": "    en part des dégâts du groupe", "c_basis_boss": "    en % des PV max du boss",
        "c_dps_full": "DPS en entier (27 272)", "c_damage_short": "Dégâts abrégés (1,92 M)", "c_class_colors": "Barres aux couleurs des classes", "c_class_icons": "Logos des classes",
        "c_rows": "{n} lignes", "c_width": "Largeur {n} px", "c_row_h": "Lignes de {n} px", "c_keep": "Garder le tableau {n} s après le combat",
        "c_keep_next": "Garder le tableau jusqu'au prochain combat", "c_import": "Reprendre les réglages de NotMeter",
        "combat_imported": "réglages de combat repris de NotMeter", "combat_no_notmeter": "NotMeter introuvable sur ce PC",
        "rec_start": "Enregistrer le trafic (5 min, diagnostic)", "rec_mark": "Repère n° {n}",
        "rec_stop": "Arrêter l'enregistrement", "rec_show": "Afficher l'enregistrement",
        "rec_on": "● enregistrement {t} · repères : {n}", "rec_saved": "enregistrement terminé",
        "fight_saved": "⚔ combat enregistré : {d} s · {dps} DPS", "fight_record": "⚔ nouveau record : {dps} DPS ({d} s)",
        "fight_vs_best": "⚔ {dps} DPS ({d} s) · ton record : {best}", "fights_menu": "Mes combats (Aion 2 Builder)",
        "fights_on": "Enregistrer mes combats", "fights_open": "Ouvrir le dossier des combats",
        "fights_all": "Aussi les combats ordinaires (sinon : boss, mannequin, JcJ)",
        "layout_ready": "Combat : rappel des sorts prêts", "ready_line": "⟳ prêt : {names}",
        "layout_auras": "Placer les auras (sorts prêts)", "auras_place": "Auras : glisse-les, puis clique la coche à droite pour verrouiller",
        "auras_none": "Auras : choisis tes sorts dans Aion 2 Builder → Compétences → Auras",
        "layout_aggro": "Combat : alerte de perte d'aggro", "aggro_line": "⚠ aggro : le boss frappe {who}",
        "tip_aggro": "Le boss vient de frapper un autre joueur avec une attaque qui te vise d'habitude (pas un sort de zone ni une mécanique qui choisit sa cible) : reprends-le (Provocation…).",
        "capture_game_only": "Capture limitée aux connexions du jeu (essai)", "capture_restart": "capture : prise en compte au prochain lancement",
        "auto_update": "Mises à jour automatiques", "update_auto": "v{nv} prête : installée quand tu quitteras",
        "tip_ready": "Tes sorts à recharge d'au moins 8 s déjà lancés dans ce combat et prêts depuis plus de 2 s sans être relancés. Recharge : le plus petit écart vu entre deux de tes lancers du sort, sinon celle du jeu − 10 %. ⋯ → Affichage pour couper ce rappel.",
        "layout_farm": "Rendement de la session (par heure)", "farm_reset": "Remettre le rendement à zéro", "farm_reset_done": "rendement remis à zéro",
        "farm_title": "Session {t}", "farm_clock_h": "{h} h {m:02d}", "farm_clock_m": "{m} min",
        "farm_kills": "{n} monstres/h", "farm_souls": "{n} âmes/h", "farm_kinah": "{n} Kinah/h", "farm_gathers": "{n} récoltes/h",
        "farm_none": "rien encore", "farm_soon": "par heure dans 1 min",
        "tip_farm": "Depuis {since} (lancement ou dernière remise à zéro) : {kills} monstres, {souls} âmes, {kinah} Kinah de monstres, {gathers} récoltes (ratées comprises). Par heure = total ÷ temps écoulé. Monstres : ceux qui t'ont donné des âmes ou des cristaux. ⋯ → Affichage pour remettre à zéro ou masquer.",
        "copy_board": "Copier le tableau en image", "tip_copy": "Copier ce tableau en image dans le presse-papiers : Ctrl+V dans Discord.",
        "bug_menu": "Signaler un bug…", "bug_title": "Signaler un bug", "bug_prompt": "Que s'est-il passé ? Ce que tu faisais, ce que tu attendais, ce que tu as vu.", "bug_note": "Partent avec ta description : la version, Windows, Npcap, tes réglages et la fin du journal du Pet Meter, sans les noms des persos ni ton nom Windows.", "bug_empty": "Écris d'abord ce qui s'est passé.", "bug_sending": "Envoi…", "bug_send": "Envoyer", "bug_cancel": "Annuler", "bug_sent": "Envoyé, merci ! (n° {id})", "bug_saved": "Pas envoyé (pas de clé Aion 2 Todo ou pas de réseau) : copie gardée dans {path}", "settings_synced": "réglages repris de ton autre PC",
        "board_copied": "⧉ tableau copié : Ctrl+V dans Discord", "board_copy_fail": "copie impossible (presse-papiers occupé ?)",
        "board_none": "pas de combat à copier", "c_raid": "Mode raid compact (une ligne fine par joueur, 24 au plus)",
    },
    "ru": {
        "left_to": "осталось {n} {to}",
        "to": ["до открытия", "до 2-го уровня", "до 3-го уровня"],
        "max": "МАКС", "all_open": "все уровни открыты",
        "over_max": "+{n} сверх максимума — можно не бить",
        "no_data": "Нет данных с сервера", "no_data_hint": "Перезайдите персонажем, чтобы загрузить прогресс",
        "empty": "Убейте монстра", "empty_hint": "Его прогресс появится здесь",
        "online": "в игре", "offline": "игра не найдена", "synced": "данные {t}", "unsynced": "без данных",
        "rename": "Переименовать…", "rename_title": "Имя питомца", "hide": "Убрать из списка",
        "clear": "Очистить список", "opacity": "Прозрачность", "quit": "Закрыть",
        "to_tray": "Свернуть в трей", "show_overlay": "Показать оверлей", "hide_overlay": "Скрыть оверлей",
        "auto": "Как в системе", "detect": "Определить по чату",
        "npcap_title": "Нужен Npcap",
        "npcap_hint": "Оверлей читает трафик игры через бесплатный драйвер Npcap. Установите его с официального сайта и перезапустите оверлей.",
        "download": "Скачать",
        "changed_title": "Игра изменила свои сообщения",
        "changed_hint": "После обновления игра шлёт сообщения, которые оверлей больше не узнаёт: счётчики стоят на нуле. Исправление готовится (оверлей обновится сам). Игра не затронута.",
        "auto_report": "Автоотчёт, если игра изменилась",
        "sniff_title": "Перехват не запустился",
        "sniff_hint": "Запустите оверлей от имени администратора. Если не поможет — переустановите Npcap без галочки «Restrict Npcap driver's access to Administrators only».",
        "kina": "Кина за день", "kina_full": "лимит достигнут", "kina_left": "ещё {n}", "kina_wait": "С 18.11 кина привязанная: счётчик ждёт", "kina_menu": "Кина за день",
        "hide_menu": "Автоскрытие", "hide_on": "Скрывать без добычи питомцев (появляется при наведении)", "hide_after": "Через {n} с без добычи",
        "kina_show": "Показывать", "kina_cap": "Лимит: {n}", "kina_reset": "Сбросить (сегодня)",
        "tab_pets": "ПИТОМЦЫ", "tab_gather": "СБОР", "view_auto": "АВТО", "view_locked": "ЗАКРЕПЛЕНО",
        "gather_title": "Сбор за день", "gather_full_title": "Лимит достигнут", "gather_line": "Сбор за день",
        "gather_left": "осталось {n} · сброс в {t}", "gather_eta": " · в этом темпе лимит к {t}",
        "gather_near": "Осталось {n} сборов на сегодня (неудачные тоже считаются)",
        "layout_rings": "Круг", "layout_bar": "Полоса (без круга)", "layout_mini": "Одна строка (минимум)",
        "layout_list": "Список последних монстров", "layout_width": "Ширина {n} px",
        "layout_gather_toast": "Сбор: маленькое уведомление внизу справа (без оверлея)",
        "layout_pet_toast": "Питомцы: маленькое уведомление внизу справа (накопительное, пока фармишь)",
        "hdv_start": "Цены аукциона (клавиша {k})", "hdv_stop": "Остановить сбор цен аукциона", "hdv_key": "Клавиша сбора цен аукциона",
        "hdv_title": "Цены аукциона · {k}", "hdv_shots": "снимков: {n}", "hdv_shots_1": "снимков: {n}", "hdv_prices": "цен: {n}", "hdv_prices_1": "цен: {n}",
        "hdv_hint": "Откройте аукцион и жмите {k} на каждой странице", "hdv_auto": "Цены аукциона: автоматические снимки",
        "hdv_hint_auto": "Листайте аукцион: каждая страница читается сама", "hdv_waiting": "Ожидание аукциона (игра на переднем плане)…",
        "hdv_autosend": "Аукцион закрыт: отправка цен…", "hdv_idle": "Аукцион не виден 10 мин: сбор остановлен", "hdv_reading": "Чтение снимка {n}…",
        "hdv_read": "✓ {names} · {p}", "hdv_dup": "Снимок {n}: уже прочитан", "hdv_titles": "Снимок {n}: не видно заголовков столбцов, переснимите",
        "hdv_empty": "Снимок {n}: цены не найдены · снимок сохранён: AION2-pet-meter\\hdv\\non-lue.png", "hdv_error": "Снимок {n}: не удалось прочитать",
        "hdv_old": "Снимок {n}: перезапусти Aion 2 Builder (обновление читает снаряжение)", "hdv_nogame": "Окно игры не найдено",
        "hdv_send": "Отправить", "hdv_market": "рынок: {m}", "hdv_market_none": "рынок, выбранный в Builder",
        "hdv_wait": "Отправка после последнего чтения…", "hdv_sending": "Отправка… (сайт может просыпаться до минуты)",
        "hdv_sent": "✓ Отмечено на {m}: {p}", "hdv_sent_pending": " · проверить в Builder: {n}", "hdv_failed": "✕ {e}: всё ждёт в Builder",
        "hdv_nothing": "Нечего отправлять", "hdv_confirm": "Ещё ✕, чтобы всё удалить ({p})",
        "hdv_no_builder": "Цены аукциона: откройте Aion 2 Builder один раз на этом ПК (версия 1.1.114+)",
        "toast_gather_ok": "✓ Сбор удался · +{q}", "toast_gather_better": "✓ Улучшенный сбор · +{q}", "toast_gather_fail": "✕ Сбор не удался", "toast_gather_count": "{n} / {cap} за сегодня",
        "toast_gather_item": "✓ {item} ×{q}", "toast_gather_up": "Улучшенный сбор · ", "toast_gather_eta": " · лимит к {t}",
        "toast_pet_gain": "✦ {name} +{q}", "toast_pet_up": "Уровень {n}!", "toast_pet_left": "≈ {n} уб.",
        "pace_line": "{rate} душ/ч · ≈ {eta}", "eta_min": "{n} мин", "eta_h": "{h} ч {m:02d}",
        "next_pet": "→ {name} · {zone}", "next_pet_same": "→ {name} · та же зона",
        "toast_pet_run": "Серия: убито {k} · {pets} · душ +{q}", "toast_pet_pets": "питомцев: {n}", "toast_pet_pets_1": "питомцев: {n}",
        "gather_items": "РЕСУРСЫ ЗА ДЕНЬ", "gather_more": "+ ещё ресурсов: {n}", "gather_more_1": "+ ещё ресурсов: {n}",
        "item_unknown": "предмет {id}",
        "gather_blocked": "Сбор закрыт до {t} (через {d}) : время для питомцев",
        "gather_failed": " · из них неудачных: {n}",
        "gather_servers": "ПО СЕРВЕРАМ (ОБЩИЙ ЛИМИТ)", "gather_chars": "ПО ПЕРСОНАЖАМ", "pet_line": "Питомец",
        "tab_combat": "БОЙ", "combat_boss": "Босс", "combat_dummy": "Манекен", "combat_done": "Бой окончен",
        "combat_none": "Боя нет", "combat_none_hint": "Таблица откроется, как только ты ударишь босса или манекен.",
        "combat_sub": "{total} · {dps}/с", "c_power": "Боевая мощь (после имени)",
        "combat_gone": "У этого игрока больше нет боя.", "you": "ты", "player": "Игрок",
        "p_damage": "Урон", "p_dps": "DPS", "p_share": "Доля", "p_hits": "Удары", "p_crit": "Крит", "p_time": "Время", "p_power": "мощь",
        "p_skill": "Умение", "p_max": "Макс.", "p_unknown": "Неизвестное умение", "p_back": "Со спины", "p_casts": "Исп.", "p_avg": "Сред.", "p_perfect": "Идеальный", "p_powerful": "Мощный", "p_multi": "Мульти",
        "p_crit_s": "Крит", "p_perfect_s": "Идеал.", "p_powerful_s": "Мощн.", "p_multi_s": "Мульти",
        "hist_title": "ИСТОРИЯ БОЁВ", "hist_menu": "История боёв", "hist_back": "← все бои",
        "hist_empty": "Пока нет сохранённых боёв: бои с боссом, манекеном или в группе появятся здесь после окончания.",
        "hist_players": "игроков: {n}", "hist_hint": "клик по бою: его таблица; клик по игроку: подробности", "hist_icon": "≡ история", "p_summons": "Призывы", "p_max_hit": "Макс. удар",
        "hist_players_1": "игроков: {n}", "gather_failed_1": " · из них неудачных: {n}", "over_max_short_1": "+{n} душ сверх максимума потеряно", "over_max_short": "+{n} душ сверх максимума потеряно",
        "tips_hint": "Совет: наведи курсор на подчёркнутое пунктиром, чтобы увидеть пояснение.",
        "tip_ring": "Уровень питомца (0–3). Кольца заполняются душами: 5 для 1-го уровня, 25 для 2-го, 75 для 3-го.",
        "tip_points": "Души текущего уровня / сколько нужно для следующего.",
        "tip_pips": "3 уровня питомца: закрашенный кружок — достигнут, контур — в процессе. Справа: души текущего уровня / сколько нужно.",
        "tip_maxed": "Питомец на 3-м уровне: фармить этого монстра незачем. Игра даёт кристаллы вида вместо душ; +N — души сверх максимума, потеряны.",
        "tip_bar": "3 отрезка — уровни 1, 2 и 3 (5, 25 и 75 душ).",
        "tip_kina": "Кины с монстров с ежедневного сброса против дневного лимита. Без продаж и квестов, и только пока работает Pet Meter.",
        "tip_gather_line": "Сборы за день на этом сервере против лимита 1000. Подробно — во вкладке «Сбор».",
        "tip_view_auto": "АВТО: вид следует за тем, что ты делаешь (питомцы, бой с боссом, сбор). Клик по вкладке закрепляет вид.",
        "tip_view_locked": "ЗАКРЕПЛЕНО: вид больше не меняется сам. Клик здесь — снова АВТО.",
        "tip_footer": "В игре: Pet Meter читает трафик игры. Синхронизация: последняя отправка коллекции в Aion 2 Todo. «нет ключа»: ⋯ → Aion 2 Todo → ключ.",
        "tip_menu": "Меню: вид, бой, язык, Aion 2 Todo, инструменты, обновления.",
        "tip_gather_count": "Счётчик игры: сборы, начатые сегодня на этом сервере (все персонажи), включая неудачные. Читается при входе в игру и при каждом сборе.",
        "tip_gather_sub": "Сброс по времени игры. Время до лимита — по твоему темпу за последние 30 минут. Неудачные — замеченные Pet Meter с его запуска.",
        "tip_hist_link": "Последние 50 законченных боёв (босс, манекен, группа) с подробностями по каждому игроку.",
        "tip_combat_total": "Урон всей группы по цели, затем DPS группы.",
        "c_lbl_damage": "УРОН", "c_lbl_dps": "DPS", "c_lbl_share_boss": "% HP", "c_lbl_share_group": "ДОЛЯ", "c_lbl_player": "ИГРОК · МОЩЬ",
        "tip_col_damage": "Общий урон каждого игрока по цели (с призывами).",
        "tip_col_dps": "DPS: урон ÷ длительность боя.",
        "tip_col_share_boss": "Доля от макс. HP босса ({hp} HP), как в NotMeter с «BossMaxHp». ⋯ → Бой — показать долю группы.",
        "tip_col_share_group": "Доля урона группы (всего 100 %). ⋯ → Бой — показать % HP босса.",
        "tip_stale": "Нет ударов по цели {n} с: вне зоны видимости, погиб или занят другим. Его цифры больше не растут.",
        "tip_col_player": "Игроки, бьющие твою цель; ты всегда виден. Голубым — боевая мощь, прочитанная при их появлении рядом. Клик по строке — его умения.",
        "p_share_boss": "HP босса", "tip_close": "Закрыть (Esc)",
        "tip_rates": "Со спины {back} · идеальных {perfect} · мощных {powerful} · мульти {multi}",
        "tip_k_damage": "Общий урон по цели.", "tip_k_crit": "Доля критических ударов.", "tip_k_back": "Доля ударов со спины.",
        "tip_k_perfect": "Доля ударов, отмеченных игрой как «идеальный».", "tip_k_powerful": "Доля ударов, отмеченных игрой как «мощный».",
        "tip_k_multi": "Доля ударов, отмеченных игрой как «мульти».", "tip_k_max": "Самый сильный удар в бою.",
        "tip_k_time": "Длительность боя: от первого до последнего удара по цели.",
        "tip_c_hits": "Число ударов.", "tip_c_casts": "Использования: число применений умения (одно применение может дать несколько ударов).",
        "tip_c_share": "Доля его урона от этого умения.", "tip_c_avg": "Средний урон удара.", "tip_c_max": "Самый сильный удар умения.",
        "tip_c_skill": "Его умения по урону. Наведи на умение, чтобы увидеть всё.",
        "p_more": "+ столбцы", "p_less": "− столбцы", "tip_more": "Показать или скрыть: использования, со спины, идеальные, мощные, мульти, средний.",
        "p_summons_tip": "Удары его призывов их собственными умениями.",
        "tip_unknown": "Нет в официальном списке умений (часто цепочка): название неизвестно.",
        "tip_skill": "{name}\n{hits} ударов · {casts} использований · {damage} урона\nкрит {crit} · со спины {back} · идеальных {perfect} · мощных {powerful} · мульти {multi}\nсредний {avg} · макс. {max}",
        "hist_dps": "ТВОЙ DPS", "tip_hist_dps": "Твой DPS в этом бою (лидера, если тебя там не было).",
        "menu_lang": "Язык / Language", "menu_lang_ui": "Интерфейс", "menu_lang_game": "Язык игры (имена питомцев)",
        "menu_todo": "Aion 2 Todo", "menu_tools": "Инструменты", "menu_updates": "Обновления",
        "combat_menu": "Бой", "c_damage": "Общий урон", "c_dps": "DPS", "c_share": "Вклад", "c_basis_group": "    доля урона группы", "c_basis_boss": "    % от макс. HP босса",
        "c_dps_full": "DPS целиком (27 272)", "c_damage_short": "Урон сокращённо (1,92 M)", "c_class_colors": "Полосы цветом класса", "c_class_icons": "Значки классов",
        "c_rows": "{n} строк", "c_width": "Ширина {n} px", "c_row_h": "Строки по {n} px", "c_keep": "Держать таблицу {n} с после боя",
        "c_keep_next": "Держать таблицу до следующего боя", "c_import": "Взять настройки NotMeter",
        "combat_imported": "настройки боя взяты из NotMeter", "combat_no_notmeter": "NotMeter не найден на этом ПК",
        "rec_start": "Запись для изучения вида (5 мин)", "rec_mark": "Метка № {n}",
        "rec_stop": "Остановить запись", "rec_show": "Показать запись",
        "rec_on": "● запись {t} · меток: {n}", "rec_saved": "запись сохранена",
        "fight_saved": "⚔ бой записан: {d} с · {dps} DPS", "fight_record": "⚔ новый рекорд: {dps} DPS ({d} с)",
        "fight_vs_best": "⚔ {dps} DPS ({d} с) · рекорд: {best}", "fights_menu": "Мои бои (Aion 2 Builder)",
        "fights_on": "Записывать мои бои", "fights_open": "Открыть папку боёв",
        "fights_all": "Также обычные бои (иначе: боссы, манекен, PvP)",
        "layout_ready": "Бой: напоминание о готовых умениях", "ready_line": "⟳ готово: {names}",
        "layout_auras": "Разместить ауры (готовые умения)", "auras_place": "Ауры: перетащи, затем нажми галочку справа",
        "auras_none": "Ауры: выбери умения в Aion 2 Builder → Умения → Ауры",
        "layout_aggro": "Бой: потеря агро", "aggro_line": "⚠ агро: босс бьёт {who}",
        "tip_aggro": "Босс ударил другого игрока атакой, которая обычно направлена на тебя (не АоЕ и не случайная цель): верни его (провокация…).",
        "capture_game_only": "Захват только соединений игры (тест)", "capture_restart": "захват: со следующего запуска",
        "auto_update": "Автоматические обновления", "update_auto": "v{nv} готова: установится при выходе",
        "tip_ready": "Твои умения с откатом от 8 с, уже применённые в этом бою и готовые больше 2 с, но не применённые снова. Откат: наименьший промежуток между двумя твоими применениями умения, иначе игровой − 10 %. Выключается в меню ⋯.",
        "layout_farm": "Доход за сессию (в час)", "farm_reset": "Сбросить доход за сессию", "farm_reset_done": "доход за сессию сброшен",
        "farm_title": "Сессия {t}", "farm_clock_h": "{h} ч {m:02d}", "farm_clock_m": "{m} мин",
        "farm_kills": "{n} монстров/ч", "farm_souls": "{n} душ/ч", "farm_kinah": "{n} кины/ч", "farm_gathers": "{n} сборов/ч",
        "farm_none": "пока ничего", "farm_soon": "в час — через 1 мин",
        "tip_farm": "С {since} (запуск или последний сброс): монстров {kills}, душ {souls}, кины с монстров {kinah}, сборов {gathers} (включая неудачные). В час = итог ÷ прошедшее время. Монстры — те, что дали души или кристаллы. Сброс и скрытие — в меню ⋯.",
        "copy_board": "Копировать таблицу картинкой", "tip_copy": "Скопировать таблицу картинкой в буфер обмена: Ctrl+V в Discord.",
        "bug_menu": "Сообщить об ошибке…", "bug_title": "Сообщить об ошибке", "bug_prompt": "Что случилось? Что ты делал, что ожидал, что увидел.", "bug_note": "Вместе с описанием отправятся версия, Windows, Npcap, настройки и конец журнала Pet Meter, без имён персонажей и твоего имени Windows.", "bug_empty": "Сначала опиши, что случилось.", "bug_sending": "Отправка…", "bug_send": "Отправить", "bug_cancel": "Отмена", "bug_sent": "Отправлено, спасибо! (№ {id})", "bug_saved": "Не отправлено (нет ключа Aion 2 Todo или сети): копия сохранена в {path}", "settings_synced": "настройки взяты с другого ПК",
        "board_copied": "⧉ таблица скопирована: Ctrl+V в Discord", "board_copy_fail": "не удалось скопировать (буфер обмена занят?)",
        "board_none": "нет боя для копирования", "c_raid": "Компактный режим рейда (тонкая строка на игрока, до 24)",
    },
    "en": {
        "left_to": "{n} more {to}",
        "to": ["to unlock", "to level 2", "to level 3"],
        "max": "MAX", "all_open": "all levels unlocked",
        "over_max": "+{n} past max — safe to skip",
        "no_data": "No server data yet", "no_data_hint": "Re-enter the world with your character to load progress",
        "empty": "Kill a monster", "empty_hint": "Its progress will show up here",
        "online": "in game", "offline": "game not found", "synced": "data {t}", "unsynced": "no data",
        "rename": "Rename…", "rename_title": "Pet name", "hide": "Remove from list",
        "clear": "Clear list", "opacity": "Opacity", "quit": "Close",
        "to_tray": "Hide to tray", "show_overlay": "Show overlay", "hide_overlay": "Hide overlay",
        "auto": "Match system", "detect": "Detect from chat",
        "npcap_title": "Npcap is required",
        "npcap_hint": "The overlay reads game traffic through the free Npcap driver. Install it from the official site, then restart the overlay.",
        "download": "Download",
        "changed_title": "The game changed its messages",
        "changed_hint": "Since its last update, the game sends messages the Pet Meter no longer recognizes: counters stay at zero. A fix is on the way (the Pet Meter updates itself). Your game is not affected.",
        "auto_report": "Automatic report if the game changes",
        "sniff_title": "Capture didn't start",
        "sniff_hint": "Run the overlay as administrator. If that doesn't help, reinstall Npcap with \"Restrict Npcap driver's access to Administrators only\" unchecked.",
        "kina": "Kinah today", "kina_full": "cap reached", "kina_left": "{n} left", "kina_wait": "Bound Kinah since Nov 18: counter on hold", "kina_menu": "Daily Kinah",
        "hide_menu": "Auto-hide", "hide_on": "Hide without pet loot (comes back on hover)", "hide_after": "After {n} s without loot",
        "kina_show": "Show", "kina_cap": "Cap: {n}", "kina_reset": "Reset (today)",
        "tab_pets": "PETS", "tab_gather": "GATHERING", "view_auto": "AUTO", "view_locked": "LOCKED",
        "gather_title": "Gathering today", "gather_full_title": "Cap reached", "gather_line": "Gathering today",
        "gather_left": "{n} left · resets at {t}", "gather_eta": " · at this pace, cap around {t}",
        "gather_near": "Only {n} gathers left today (failures count)",
        "layout_rings": "Circle", "layout_bar": "Bar (no circle)", "layout_mini": "One line (minimal)",
        "layout_list": "List of recent monsters", "layout_width": "Width {n} px",
        "layout_gather_toast": "Gathering: small toast at bottom right (overlay stays put)",
        "layout_pet_toast": "Pets: small toast at bottom right (adds up while you farm)",
        "hdv_start": "Market price run (key {k})", "hdv_stop": "Stop the market price run", "hdv_key": "Market price run key",
        "hdv_title": "Market run · {k}", "hdv_shots": "{n} shots", "hdv_shots_1": "{n} shot", "hdv_prices": "{n} prices", "hdv_prices_1": "{n} price",
        "hdv_hint": "Open the Market, then {k} on each page", "hdv_auto": "Market run: automatic captures",
        "hdv_hint_auto": "Browse the Market: each page is read on its own", "hdv_waiting": "Waiting for the Market (game in front)…",
        "hdv_autosend": "Market closed: sending prices…", "hdv_idle": "No Market seen for 10 min: run stopped", "hdv_reading": "Reading shot {n}…",
        "hdv_read": "✓ {names} · {p}", "hdv_dup": "Shot {n}: already read", "hdv_titles": "Shot {n}: column titles not seen, take it again",
        "hdv_empty": "Shot {n}: no price read · image kept: AION2-pet-meter\\hdv\\non-lue.png", "hdv_error": "Shot {n}: could not read it",
        "hdv_old": "Shot {n}: restart Aion 2 Builder (its update reads gear on the Market)", "hdv_nogame": "Game window not found",
        "hdv_send": "Send", "hdv_market": "market: {m}", "hdv_market_none": "market chosen in the Builder",
        "hdv_wait": "Sending after the last read…", "hdv_sending": "Sending… (the site may take a minute to wake up)",
        "hdv_sent": "✓ Noted on {m}: {p}", "hdv_sent_pending": " · {n} to check in the Builder", "hdv_failed": "✕ {e}: everything waits in the Builder",
        "hdv_nothing": "Nothing to send", "hdv_confirm": "✕ again to discard everything ({p})",
        "hdv_no_builder": "Market run: open Aion 2 Builder once on this PC (version 1.1.114 or later)",
        "toast_gather_ok": "✓ Gathered · +{q}", "toast_gather_better": "✓ Higher-grade gather · +{q}", "toast_gather_fail": "✕ Gathering failed", "toast_gather_count": "{n} / {cap} today",
        "toast_gather_item": "✓ {item} ×{q}", "toast_gather_up": "Higher grade · ", "toast_gather_eta": " · cap around {t}",
        "toast_pet_gain": "✦ {name} +{q}", "toast_pet_up": "Level {n} reached!", "toast_pet_left": "≈ {n} kills",
        "skip_hint": "no need to farm it", "pace_line": "{rate} souls/h · ≈ {eta}", "eta_min": "{n} min", "eta_h": "{h} h {m:02d}",
        "tip_pace": "Your pace on this pet since you started farming it without a break longer than 5 minutes, and the time left at this pace for its next level.",
        "next_pet": "→ {name} · {zone}", "next_pet_same": "→ {name} · same zone",
        "tip_next_pet": "Suggestion: a pet not yet at level 3 whose monster is in the same zone, otherwise on the same map (MetaBot.GG pet database, read from Aion 2 Todo).",
        "toast_pet_run": "Run: {k} kills · {pets} · +{q} souls", "toast_pet_pets": "{n} pets", "toast_pet_pets_1": "{n} pet",
        "gather_items": "RESOURCES TODAY", "gather_more": "+ {n} more resources", "gather_more_1": "+ {n} more resource",
        "item_unknown": "item {id}",
        "gather_blocked": "Gathering blocked until {t} (in {d}): time for pets",
        "gather_failed": " · {n} of them failed",
        "gather_servers": "PER SERVER (SHARED BY CHARACTERS)", "gather_chars": "PER CHARACTER", "pet_line": "Pet",
        "tab_combat": "COMBAT", "combat_boss": "Boss", "combat_dummy": "Training dummy", "combat_done": "Fight over",
        "combat_none": "No fight in progress", "combat_none_hint": "The board opens as soon as you hit a boss or the dummy.",
        "combat_sub": "{total} · {dps}/s", "c_power": "Combat power (after the name)",
        "combat_gone": "No fight in progress for this player.", "you": "you", "player": "Player",
        "p_damage": "Damage", "p_dps": "DPS", "p_share": "Share", "p_hits": "Hits", "p_crit": "Crit", "p_time": "Time", "p_power": "power",
        "p_skill": "Skill", "p_max": "Max", "p_unknown": "Unknown skill", "p_back": "Back", "p_casts": "Uses", "p_avg": "Avg", "p_perfect": "Perfect", "p_powerful": "Powerful", "p_multi": "Multi",
        "p_crit_s": "Crit", "p_perfect_s": "Perf.", "p_powerful_s": "Pow.", "p_multi_s": "Multi",
        "hist_title": "FIGHT HISTORY", "hist_menu": "Fight history", "hist_back": "← all fights",
        "hist_empty": "No fight kept yet: each boss, dummy or group fight is added here when it ends.",
        "hist_players": "{n} players", "hist_hint": "click a fight: its board; click a player: their details", "hist_icon": "≡ history", "p_summons": "Summons", "p_max_hit": "Max hit",
        "hist_players_1": "{n} player", "gather_failed_1": " · {n} of them failed", "over_max_short_1": "+{n} soul lost beyond max", "over_max_short": "+{n} souls lost beyond max",
        "tips_hint": "Tip: hover what is underlined with dots for an explanation.",
        "tip_ring": "Pet level (0 to 3). The rings fill with its souls: 5 for level 1, 25 for level 2, 75 for level 3.",
        "tip_points": "Souls of the current level / souls needed for the next one.",
        "tip_pips": "The pet's 3 levels: filled dot = reached, ring = in progress. Right: souls of the current level / souls needed.",
        "tip_maxed": "Pet at level 3: no need to farm this monster. The game gives genus crystals instead of souls; +N = souls received beyond max, lost.",
        "tip_bar": "3 segments = levels 1, 2 and 3 (5, 25 and 75 souls).",
        "tip_kina": "Kinah earned from monsters since the daily reset, against the daily cap. Not sales or quests, and only while the Pet Meter runs. ⋯ → Daily Kinah for the cap.",
        "tip_gather_line": "Today's gathers on this server against the 1,000 limit. Gathering tab for details.",
        "tip_view_auto": "AUTO: the view follows what you do (pets, boss fight, gathering). Click a tab to keep the view on it.",
        "tip_view_locked": "LOCKED: the view no longer changes by itself. Click here to go back to AUTO.",
        "tip_footer": "In game: the Pet Meter reads the game traffic (\"game not found\": start the game; check Npcap). Sync: last upload of your collection to Aion 2 Todo. \"no key\": ⋯ → Aion 2 Todo → Sync key.",
        "tip_menu": "Menu: display, combat, language, Aion 2 Todo, tools, updates.",
        "tip_gather_count": "The game's counter: gathers started today on this server (all your characters), failures included. Read when you enter the game, then at each gather.",
        "tip_gather_sub": "Daily reset at the game's reset time. The cap time assumes your pace over the last 30 minutes. Failures are those seen by the Pet Meter since it started.",
        "tip_hist_link": "The last 50 finished fights (boss, dummy, group), with each player's details.",
        "tip_combat_total": "Damage of the whole group on your target, then the group's DPS.",
        "c_lbl_damage": "DAMAGE", "c_lbl_dps": "DPS", "c_lbl_share_boss": "% HP", "c_lbl_share_group": "SHARE", "c_lbl_player": "PLAYER · POWER",
        "tip_col_damage": "Each player's total damage on your target (summons included).",
        "tip_col_dps": "DPS: damage ÷ fight duration.",
        "tip_col_share_boss": "Share of the boss max HP ({hp} HP), like NotMeter set to \"BossMaxHp\". ⋯ → Combat to show the group share instead.",
        "tip_col_share_group": "Share of the group's damage (100% in total). ⋯ → Combat to show % of the boss HP instead.",
        "tip_stale": "No hit on the target for {n} s: out of range, dead or busy elsewhere. Their numbers have stopped.",
        "tip_col_player": "Players hitting your target, you always shown. In cyan, their combat power, read when they appear near you. Click a row: their skills.",
        "p_share_boss": "Boss HP", "tip_close": "Close (Esc)",
        "tip_rates": "Back {back} · perfect {perfect} · powerful {powerful} · multi {multi}",
        "tip_k_damage": "Total damage on the target.", "tip_k_crit": "Share of critical hits.", "tip_k_back": "Share of hits from behind.",
        "tip_k_perfect": "Share of hits the game marks as \"perfect\".", "tip_k_powerful": "Share of hits the game marks as \"powerful\".",
        "tip_k_multi": "Share of hits the game marks as \"multi-hit\".", "tip_k_max": "Their biggest hit of the fight.",
        "tip_k_time": "Fight duration: from the first to the last hit on the target.",
        "tip_c_hits": "Number of hits.", "tip_c_casts": "Uses: number of casts (one cast can land several hits).",
        "tip_c_share": "Share of their damage done by this skill.", "tip_c_avg": "Average damage per hit.", "tip_c_max": "Biggest hit of this skill.",
        "tip_c_skill": "Their skills, most damage first. Hover a skill for all its details.",
        "p_more": "+ columns", "p_less": "− columns", "tip_more": "Show or hide: uses, back, perfect, powerful, multi, average.",
        "p_summons_tip": "Hits of their summons with their own skills.",
        "tip_unknown": "Not in the official skill list (often a chain skill): its name is unknown.",
        "tip_skill": "{name}\n{hits} hits · {casts} uses · {damage} damage\ncrit {crit} · back {back} · perfect {perfect} · powerful {powerful} · multi {multi}\naverage {avg} · max {max}",
        "hist_dps": "YOUR DPS", "tip_hist_dps": "Your DPS in this fight (the top player's if you were not in it).",
        "menu_lang": "Language / Langue", "menu_lang_ui": "Interface", "menu_lang_game": "Game language (pet names)",
        "menu_todo": "Aion 2 Todo", "menu_tools": "Tools", "menu_updates": "Updates",
        "combat_menu": "Combat", "c_damage": "Total damage", "c_dps": "DPS", "c_share": "Contribution", "c_basis_group": "    as share of group damage", "c_basis_boss": "    as % of boss max HP",
        "c_dps_full": "Full DPS (27,272)", "c_damage_short": "Short damage (1.92 M)", "c_class_colors": "Bars in class colors", "c_class_icons": "Class icons",
        "c_rows": "{n} rows", "c_width": "Width {n} px", "c_row_h": "{n} px rows", "c_keep": "Keep the board {n} s after the fight",
        "c_keep_next": "Keep the board until the next fight", "c_import": "Take NotMeter's settings",
        "combat_imported": "combat settings taken from NotMeter", "combat_no_notmeter": "NotMeter not found on this PC",
        "rec_start": "Record traffic (5 min, diagnostics)", "rec_mark": "Mark #{n}",
        "rec_stop": "Stop recording", "rec_show": "Show recording",
        "rec_on": "● recording {t} · marks: {n}", "rec_saved": "recording saved",
        "fight_saved": "⚔ fight saved: {d} s · {dps} DPS", "fight_record": "⚔ new record: {dps} DPS ({d} s)",
        "fight_vs_best": "⚔ {dps} DPS ({d} s) · your best: {best}", "fights_menu": "My fights (Aion 2 Builder)",
        "fights_on": "Record my fights", "fights_open": "Open the fights folder",
        "fights_all": "Ordinary fights too (otherwise: bosses, dummy, PvP)",
        "layout_ready": "Combat: ready-skill reminder", "ready_line": "⟳ ready: {names}",
        "layout_auras": "Place the auras (ready skills)", "auras_place": "Auras: drag them, then click the tick on the right to lock",
        "auras_none": "Auras: pick your skills in Aion 2 Builder → Skills → Auras",
        "layout_aggro": "Combat: aggro loss alert", "aggro_line": "⚠ aggro: the boss hits {who}",
        "tip_aggro": "The boss just hit another player with an attack that usually targets you (not an AoE or a random-target mechanic): taunt it back.",
        "capture_game_only": "Capture only the game's connections (trial)", "capture_restart": "capture: applies at next launch",
        "auto_update": "Automatic updates", "update_auto": "v{nv} ready: installs when you quit",
        "tip_ready": "Your skills with a cooldown of 8 s or more, already used in this fight and ready for over 2 s without being used again. Cooldown: the shortest gap seen between two of your casts of the skill, otherwise the game's minus 10 %. Turn it off in the ⋯ menu.",
        "layout_farm": "Session yield (per hour)", "farm_reset": "Reset session yield", "farm_reset_done": "session yield reset",
        "farm_title": "Session {t}", "farm_clock_h": "{h} h {m:02d}", "farm_clock_m": "{m} min",
        "farm_kills": "{n} kills/h", "farm_souls": "{n} souls/h", "farm_kinah": "{n} Kinah/h", "farm_gathers": "{n} gathers/h",
        "farm_none": "nothing yet", "farm_soon": "per hour in 1 min",
        "tip_farm": "Since {since} (launch or last reset): {kills} kills, {souls} souls, {kinah} Kinah from monsters, {gathers} gathers (failures included). Per hour = total ÷ elapsed time. Kills: monsters that gave you souls or crystals. ⋯ → Display to reset or hide it.",
        "copy_board": "Copy the board as an image", "tip_copy": "Copy this board as an image to the clipboard: Ctrl+V in Discord.",
        "bug_menu": "Report a bug…", "bug_title": "Report a bug", "bug_prompt": "What happened? What you were doing, what you expected, what you saw.", "bug_note": "Sent with your description: the version, Windows, Npcap, your settings and the end of the Pet Meter log, without character names or your Windows name.", "bug_empty": "Describe what happened first.", "bug_sending": "Sending…", "bug_send": "Send", "bug_cancel": "Cancel", "bug_sent": "Sent, thanks! (no. {id})", "bug_saved": "Not sent (no Aion 2 Todo key or no network): copy kept in {path}", "settings_synced": "settings taken from your other PC",
        "board_copied": "⧉ board copied: Ctrl+V in Discord", "board_copy_fail": "copy failed (clipboard busy?)",
        "board_none": "no fight to copy", "c_raid": "Compact raid mode (one thin row per player, up to 24)",
    },
}


def run_overlay():
    import ctypes
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import simpledialog

    try:  # реальные пиксели экрана - нужны для снимка окна игры
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

    tr = Tracker()
    if tr.auto_update and install_pending_update():  # mise à jour restée en attente : installée avant d'ouvrir l'overlay
        return
    threading.Thread(target=repair_builder, daemon=True).start()  # Builder resté sans exe après une mise à jour (v1.1.127 et avant)
    FIGHTS.enabled = tr.record_fights
    FIGHTS.all_kinds = tr.record_all_fights
    threading.Thread(target=tidy, args=(tr.record_all_fights,), daemon=True).start()  # ménage du dossier, sans retarder l'ouverture
    FIGHTS.name = tr.char or ""

    def lang_table():
        code = tr.ui_lang or ui_language()
        return {**TEXT["fr"], **TEXT.get(code, TEXT["fr"])}  # sans traduction : français (textes manquants aussi)

    L = lang_table()

    def plural(n, key):
        """Texte accordé : la clé key_1 pour 0 ou 1, key au-delà ; {n} remplacé (plus de « joueur(s) »)."""
        return L[key + "_1" if n <= 1 else key].format(n=kfmt(int(n)))

    # Палитра: глубина Бездны, эфир, золото даэвов; розовый - души, ушедшие впустую.
    def palette(name):
        t = THEMES.get(name or "abysse", THEMES["abysse"])
        return t["bg"], t["rim"], t["accent"], t["gold"], t["rose"], t["text"], t["mist"], t["done"]

    ABYSS, RIM, AETHER, GOLD, ROSE, PEARL, MIST, DONE = palette(tr.theme)
    # Couleur du nom d'une ressource selon son rang, comme dans le jeu : normal blanc, « d'une grande pureté » / « fraîche »
    # vert (Rare), « pur » bleu (Épique), « éclatant » jaune (Unique). Teintes plus sombres sur le thème clair.
    _light = int(ABYSS[1:3], 16) > 0x80
    RANK_COLORS = {2: "#2E8A3A" if _light else "#52B35C", 3: "#1F6FB0" if _light else "#3D94D8", 4: GOLD}

    def mix(c1, c2, t):
        """Couleur entre c1 et c2 (t = part de c2), pour les fonds teintés."""
        a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
        return "#" + "".join(f"{round(x + (y - x) * t):02X}" for x, y in zip(a, b))
    # Premier lancement : les réglages du tableau de combat de NotMeter, s'il est installé sur ce PC (une seule fois ;
    # menu ⋯ → Combat pour les reprendre plus tard).
    notmeter_imported = False
    if not tr.combat_imported:
        found = notmeter_combat_settings()
        if found:
            tr.combat.update(found)
            notmeter_imported = True
        tr.combat_imported = True
        tr.save()
    LIVE.keep = tr.combat["keep"]
    LIVE.history = load_history()  # combats gardés des sessions précédentes (fenêtre Historique)
    hist_saved = {"v": LIVE.history_version}
    # Largeur : celle des vues Familiers et Récolte (menu Affichage), ou celle du tableau de combat (menu Combat).
    W, PAD, HERO_H, ROW_H, FOOT_H, ROWS = tr.width, 14, 80, 24, 24, 5
    RADII = (18, 25, 32)  # кольца уровней 1-3: чем больше порог, тем больше кольцо
    RING_W = 4

    events = queue.Queue()
    online = {"v": False}

    root = tk.Tk()
    root.title(APP_NAME)
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.94)
    root.configure(bg=ABYSS)

    fams = set(tkfont.families())
    pick = lambda *names: next((n for n in names if n in fams), "Segoe UI")
    SERIF = pick("Sitka Subheading Semibold", "Sitka Text Semibold", "Georgia")
    SERIF_S = pick("Sitka Small", "Sitka Text", "Georgia")
    NUM = pick("Bahnschrift SemiBold Condensed", "Bahnschrift", "Segoe UI Semibold")
    NUM_M = pick("Bahnschrift SemiCondensed", "Bahnschrift", "Segoe UI")
    CAP = pick("Bahnschrift Light SemiCondensed", "Bahnschrift Light", "Segoe UI")
    f_hero_name = tkfont.Font(family=SERIF, size=14)
    f_row_name = tkfont.Font(family=SERIF_S, size=10)
    f_big = (NUM, 18)
    f_ring = (NUM, 15)  # chiffre au centre du cercle
    f_mid = (NUM_M, 12)
    f_num = (NUM, 11)
    f_cap = (CAP, 8)
    f_tab = (NUM, 9)  # onglets Familiers / Récolte
    f_cap_font = tkfont.Font(family=CAP, size=8)  # pour mesurer le texte du pied
    f_mid_font = tkfont.Font(family=NUM_M, size=12)  # pour raccourcir le nom de la ressource du petit message

    cv = tk.Canvas(root, width=W, height=200, bg=ABYSS, highlightthickness=0, bd=0)
    cv.pack()

    # Infobulles : survol d'un élément souligné de pointillés (curseur « ? »). L'astuce du pied le dit tant qu'aucune
    # infobulle n'a encore été vue.
    f_tip = ("Segoe UI", 9)
    tip_colors = lambda: (mix(ABYSS, RIM, 0.35), PEARL, RIM)

    def tips_seen():
        if not tr.tips_seen:
            tr.tips_seen = True
            dirty["v"] = True
            root.after(50, draw)
    tips = Tips(cv, tip_colors, f_tip, on_shown=tips_seen)

    def tipped(c, t, item, text, underline=True, ask=True):
        """Un élément (ou une liste) du canevas c avec une infobulle (t) : souligné de pointillés et curseur « ? », pour
        qu'on sache qu'on peut le survoler. underline=False pour une image (cercle, pastilles) ; ask=False pour un
        élément déjà cliquable (une ligne de joueur), qui garde la main."""
        items = list(item) if isinstance(item, (list, tuple)) else [item]
        if underline:
            x0, _, x1, y1 = c.bbox(items[0])
            items.append(c.create_line(x0, y1 - 1, x1, y1 - 1, fill=MIST, dash=(1, 2)))
        if ask:
            for i in items:
                c.addtag_withtag("tipq", i)
        t.add(items, text)
        return items[0]

    try:  # скруглённые углы Windows 11
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
    except Exception:
        pass
    pos = tr.pos or [24, 180]  # по умолчанию - под игровыми индикаторами слева
    root.geometry(f"+{pos[0]}+{pos[1]}")

    hits = []        # (y0, y1, mid) - для меню по строкам
    problem = {"v": None}  # (ключ заголовка, ключ пояснения, ссылка или None)
    anim = {"mid": None, "p": None, "from": 0.0, "to": 0.0, "t0": 0.0}
    ANIM_SEC = 0.45

    def progress(mid):
        """Прогресс одним числом 0..3: уровень + доля текущего кольца."""
        lvl, pts, need, _ = tr.view(mid)
        return float(lvl) if need is None else lvl + pts / need

    def fit(text, font, width):
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    # --- Rendu lissé : Tk ne lisse pas les cercles sous Windows (bords pixelisés). On dessine avec
    # Pillow à 4x puis on réduit (antialiasing), et on pose l'image sur le canvas.
    from PIL import Image, ImageDraw, ImageTk
    SS = 4
    img_cache = {}

    def rgba(c, a=255):
        return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16), a

    def smooth(key, w, h, paint):
        # Cache des dernières images servies (les plus anciennes s'en vont une à une) : vidé d'un coup à 400 images, il
        # gardait jusqu'à ~8 Mo d'images d'animation jamais resservies, et pouvait effacer une image du dessin en cours.
        ph = img_cache.pop(key, None)
        if ph is None:
            while len(img_cache) >= 150:
                del img_cache[next(iter(img_cache))]
            im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
            paint(ImageDraw.Draw(im))
            ph = ImageTk.PhotoImage(im.resize((w, h), Image.Resampling.LANCZOS))
        img_cache[key] = ph  # remise en fin : la plus récemment servie
        return ph

    def draw_sigil(cx, cy, p, dim=False, maxed=False):
        size = 2 * (RADII[-1] + RING_W) + 4
        c = size * SS / 2

        def paint(d):
            for k, r in enumerate(RADII):
                o = (r + RING_W / 2) * SS
                box = (c - o, c - o, c + o, c + o)
                d.ellipse(box, outline=rgba(RIM), width=RING_W * SS)
                fill = 0.0 if dim else min(max(p - k, 0.0), 1.0)
                if fill >= 1.0:
                    d.ellipse(box, outline=rgba(DONE if maxed else GOLD), width=RING_W * SS)
                elif fill > 0:
                    d.arc(box, -90, -90 + 360 * fill, fill=rgba(AETHER), width=RING_W * SS)
        img = smooth(("sigil", round(p, 3), dim, maxed, RIM, GOLD, AETHER, DONE), size, size, paint)
        return cv.create_image(cx, cy, image=img)

    def draw_pips(x, cy, lvl, pts, maxed=False):
        # trois pastilles de taille croissante = les paliers 5 / 25 / 75
        def paint(d):
            for k, dd in enumerate((5, 7, 9)):
                x0 = (k * 13) * SS
                box = (x0, (10 - dd) / 2 * SS, x0 + dd * SS, (10 + dd) / 2 * SS)
                if maxed:
                    d.ellipse(box, fill=rgba(DONE))
                elif k < lvl:
                    d.ellipse(box, fill=rgba(GOLD))
                elif k == lvl and pts:
                    d.ellipse(box, outline=rgba(AETHER), width=int(1.5 * SS))
                else:
                    d.ellipse(box, outline=rgba(RIM), width=int(1.5 * SS))
        img = smooth(("pips", lvl, bool(pts), maxed, GOLD, AETHER, RIM, DONE), 36, 10, paint)
        return cv.create_image(x, cy, image=img, anchor="w")

    def draw_bar(x, y, w, h, p, maxed=False):
        """Barre en 3 segments (un par niveau), bouts arrondis."""
        gap = 4

        def paint(d):
            seg = (w - 2 * gap) / 3
            for k in range(3):
                x0 = k * (seg + gap)
                box = (x0 * SS, 0, (x0 + seg) * SS, h * SS)
                d.rounded_rectangle(box, radius=h * SS / 2, fill=rgba(RIM))
                fill = 1.0 if maxed else min(max(p - k, 0.0), 1.0)
                if fill > 0:
                    color = DONE if maxed else GOLD if fill >= 1 else AETHER
                    fw = max(seg * fill, h)
                    d.rounded_rectangle((x0 * SS, 0, (x0 + fw) * SS, h * SS), radius=h * SS / 2, fill=rgba(color))
        img = smooth(("bar", w, h, round(p, 3), maxed, RIM, GOLD, AETHER, DONE), w, h, paint)
        return cv.create_image(x, y, image=img, anchor="nw")

    farm_ready = {"v": False}  # la base « où farmer » vient d'arriver (fil à part) : à redessiner au prochain passage

    def pace_text(mid, left):
        """« 85 âmes/h · ≈ 12 min » : le rythme sur ce familier et le temps restant pour son niveau ; None sans rythme connu."""
        rate = tr.pet_pace(mid)
        if not rate or left <= 0:
            return None
        mins = max(1, int(round(left * 60.0 / rate)))
        eta = L["eta_min"].format(n=mins) if mins < 60 else L["eta_h"].format(h=mins // 60, m=mins % 60)
        return L["pace_line"].format(rate=kfmt(int(round(rate))), eta=eta)

    def next_pet(hero):
        """« → Kérubian · même zone » : le familier à farmer après celui-ci (au max) ; None tant que la base n'est pas lue
        (elle l'est au premier besoin) ou si rien ne convient."""
        PET_FARM.ensure(on_ready=lambda: farm_ready.__setitem__("v", True))
        nxt = PET_FARM.next_after(tr, hero)
        if nxt is None:
            return None
        return (L["next_pet_same"] if nxt[1] is None else L["next_pet"]).format(name=tr.name(nxt[0]), zone=nxt[1])

    def draw():
        nonlocal W
        cv.delete("all")
        tips.clear()
        hits.clear()
        layout = tr.layout or "rings"
        shown = [m for m in tr.recent if m not in tr.hidden][:((3 if layout == "mini" else ROWS) if tr.show_list else 0) + 1]
        hero, rest = (shown[0] if shown else None), shown[1:]
        hero_bottom = PAD + HERO_H
        W = tr.combat["width"] if view_now() == "combat" and not problem["v"] else tr.width
        cv.config(width=W)
        if view_now() == "combat" and not problem["v"]:
            draw_combat(hero)
            return
        if GATHER_READY and view_now() == "gather" and not problem["v"]:
            draw_gather(hero)
            return

        if layout != "rings" and not problem["v"]:
            hero_bottom = draw_compact_hero(hero, layout)
            draw_rest(rest, hero_bottom)
            return
        # --- главный монстр (или ошибка, которую нужно исправить)
        cx, cy = PAD + RADII[-1] + 2, PAD + HERO_H / 2 - 2
        tx, tw = PAD + 2 * RADII[-1] + 22, W - PAD - (PAD + 2 * RADII[-1] + 22)
        if problem["v"]:
            title, hint, url = problem["v"]
            draw_sigil(cx, cy, 0, dim=True)
            cv.create_text(cx, cy, text="!", fill=ROSE, font=f_ring)
            cv.create_text(tx, PAD + 14, text=L[title], fill=PEARL, font=f_hero_name, anchor="w")
            hint_id = cv.create_text(tx, PAD + 30, text=L[hint], fill=MIST, font=f_cap, anchor="nw", width=tw)
            bottom = cv.bbox(hint_id)[3]
            if url:
                link = cv.create_text(tx, bottom + 6, text=f"{L['download']} → {url.split('//')[1].split('/')[0]}",
                                      fill=AETHER, font=f_mid, anchor="nw", tags=("link",))
                bottom = cv.bbox(link)[3]
            hero_bottom = max(hero_bottom, bottom + 12)
            rest = shown
        elif hero is None:
            draw_sigil(cx, cy, 0, dim=True)
            cv.create_text(cx, cy, text="—", fill=MIST, font=f_ring)
            title, hint = (L["empty"], L["empty_hint"]) if tr.synced else (L["no_data"], L["no_data_hint"])
            cv.create_text(tx, cy - 14, text=fit(title, f_hero_name, tw), fill=PEARL, font=f_hero_name, anchor="w")
            cv.create_text(tx, cy + 6, text=hint, fill=MIST, font=f_cap, anchor="nw", width=tw)
        else:
            lvl, pts, need, extra = tr.view(hero)
            p = anim["p"] if anim["mid"] == hero and anim["p"] is not None else progress(hero)
            if need is None:
                # Familier au max : fond teinté sur tout le bloc, pour le voir d'un coup d'œil.
                cv.create_rectangle(1, 1, W - 2, PAD + HERO_H, fill=mix(ABYSS, DONE, 0.18), outline="")
            ring = draw_sigil(cx, cy, p, maxed=need is None)
            # Au centre, le niveau (le reste à faire est dit juste à côté) ; au max, ✓ ou les âmes perdues au-delà.
            if need is None:
                center = cv.create_text(cx, cy, text=(f"+{extra}" if extra else "✓"), fill=DONE, font=f_ring)
            else:
                center = cv.create_text(cx, cy, text=str(lvl), fill=PEARL, font=f_ring)
            tipped(cv, tips, [ring, center], L["tip_maxed"] if need is None else L["tip_ring"], underline=False)
            cv.create_text(tx, cy - 20, text=fit(tr.name(hero), f_hero_name, tw),
                           fill=MIST if need is None else PEARL, font=f_hero_name, anchor="w")
            if need is None:
                badge = cv.create_text(tx + 7, cy + 4, text=L["maxed_short"], fill=ABYSS, font=f_num, anchor="w")
                x0, y0, x1, y1 = cv.bbox(badge)
                pill = cv.create_rectangle(x0 - 7, y0 - 2, x1 + 7, y1 + 2, fill=DONE, outline="")
                cv.tag_lower(pill, badge)
                tipped(cv, tips, [badge, pill], L["tip_maxed"], underline=False)
                nxt = next_pet(hero)
                hint = cv.create_text(tx, cy + 21, text=fit(nxt or L["skip_hint"], f_cap_font, tw), fill=DONE, font=f_cap, anchor="w")
                if nxt:
                    tipped(cv, tips, hint, L["tip_next_pet"], underline=False)
                if extra:
                    cv.create_text(tx, cy + 33, text=plural(extra, "over_max_short"), fill=MIST, font=f_cap, anchor="w")
            else:
                tipped(cv, tips, cv.create_text(tx, cy + 4, text=f"{pts} / {need}", fill=AETHER, font=f_mid, anchor="w"), L["tip_points"])
                left = L["left_to"].format(n=need - pts, to=L["to"][lvl])
                if tr.last_gain.get(hero):  # au même nombre d'âmes que son dernier monstre
                    left += " · " + L["toast_pet_left"].format(n=-(-(need - pts) // tr.last_gain[hero]))
                cv.create_text(tx, cy + 22, text=fit(left, f_cap_font, tw), fill=MIST, font=f_cap, anchor="w")
                pace = pace_text(hero, need - pts)
                if pace:
                    tipped(cv, tips, cv.create_text(tx, cy + 35, text=fit(pace, f_cap_font, tw), fill=AETHER, font=f_cap, anchor="w"),
                           L["tip_pace"], underline=False)
            hits.append((0, PAD + HERO_H, hero))

        draw_rest(rest, hero_bottom)

    def draw_rest(rest, hero_bottom):
        """Kills récents + pied (commun à tous les affichages)."""
        y = hero_bottom
        if rest:
            cv.create_line(PAD, y + 4, W - PAD, y + 4, fill=RIM)
            y += 10
            for mid in rest:
                lvl, pts, need, extra = tr.view(mid)
                cy_r = y + ROW_H / 2
                cv.create_text(PAD, cy_r, text=fit(tr.name(mid), f_row_name, 150),
                               fill=MIST if need is None else PEARL, font=f_row_name, anchor="w")
                pips = draw_pips(W - PAD - 132, cy_r, lvl, pts, maxed=need is None)
                if need is None:
                    txt, col = (f"{L['maxed_short']} +{extra}", DONE) if extra else (L["maxed_short"], DONE)
                else:
                    txt, col = f"{pts} / {need}", PEARL
                value = cv.create_text(W - PAD, cy_r, text=txt, fill=col, font=f_num, anchor="e")
                tipped(cv, tips, [pips, value], L["tip_maxed"] if need is None else L["tip_pips"], underline=False)
                hits.append((y, y + ROW_H, mid))
                y += ROW_H

        # L'autre vue en une ligne : les récoltes du jour, s'il y en a eu.
        count = tr.gather_entry()["count"]
        if GATHER_READY and count:
            y = draw_side_line(y, L["gather_line"], f"{kfmt(int(count))} / {kfmt(GATHER_CAP)}", min(count / GATHER_CAP, 1.0),
                               ROSE if count >= GATHER_CAP * GATHER_NEAR else GOLD, tip=L["tip_gather_line"])
        draw_footer(y)

    def draw_footer(y, alert=False):
        """Rendement, module Kinah, messages, pied, onglets et cadre (communs aux vues Familiers et Récolte)."""
        if tr.farm_rates:
            y = draw_farm(y)
        if tr.show_kina:
            y = draw_kina(y)

        # --- подвал
        pill = update_state["v"] and not tr.auto_update  # mises à jour automatiques : pas de pastille, installée en quittant
        if info_state["v"] and time.time() < info_state["v"][1] and not pill:
            cv.create_text(PAD, y + 12, text=L[info_state["v"][0]].format(v=VERSION, **(info_state["v"][2] if len(info_state["v"]) > 2 else {})),
                           fill=AETHER, font=f_cap, anchor="w")
            y += 20
        if not tr.tips_seen:  # tant qu'aucune infobulle n'a été vue : dire qu'il y en a
            cv.create_text(PAD, y + 12, text=L["tips_hint"], fill=AETHER, font=f_cap, anchor="w")
            y += 20
        if pill:  # mise à jour téléchargée : ligne cliquable au-dessus du pied
            cv.create_text(PAD, y + 12, text="⬆ " + L["update_ready"].format(v=update_state["v"]), fill=AETHER,
                           font=f_cap, anchor="w", tags=("update",))
            y += 20
        h = y + FOOT_H + 6
        fy = h - FOOT_H / 2 - 4
        cv.create_oval(PAD, fy - 3, PAD + 6, fy + 3, fill=AETHER if online["v"] else MIST, outline="")
        state = L["online"] if online["v"] else L["offline"]
        data = L["synced"].format(t=tr.synced) if tr.synced else L["unsynced"]
        kind, val = sync_state["v"]
        sync_txt = {"ok": L["sync_ok"].format(t=val), "error": L["sync_err"].format(m=val), "nokey": L["sync_nokey"],
                    "waiting": L["sync_waiting"]}.get(kind)
        if not sync_txt and tr.synced and tr.synced.startswith("site"):
            sync_txt = L["site_data"].format(t=tr.synced[5:])
        foot = f"{state} · " + (sync_txt if sync_txt else data)  # la synchro (heure) suffit quand elle marche
        if RECORDER.active:
            left = RECORDER.remaining()
            foot = L["rec_on"].format(t=f"{left // 60}:{left % 60:02d}", n=RECORDER.marks)
        status = cv.create_text(PAD + 12, fy, text=fit(foot, f_cap_font, W - 2 * PAD - 34),
                                fill=ROSE if RECORDER.active or kind in ("error", "nokey") else MIST, font=f_cap, anchor="w")
        tipped(cv, tips, status, L["tip_footer"])
        tipped(cv, tips, cv.create_text(W - PAD, fy, text="⋯", fill=MIST, font=f_mid, anchor="e", tags="menu"), L["tip_menu"], underline=False, ask=False)

        if tabs_shown():  # tout descend sous les onglets
            cv.move("all", 0, TABS_H)
            hits[:] = [(y0 + TABS_H, y1 + TABS_H, mid) for y0, y1, mid in hits]
            draw_tabs()
            h += TABS_H
        cv.create_rectangle(0, 0, W - 1, h - 1, outline=ROSE if alert else RIM)

        cv.config(height=h)
        root.geometry(f"{W}x{h}")

    def tabs_shown():
        return (tr.layout or "rings") != "mini"

    def draw_tabs():
        """Onglets Familiers / Récolte (clic : vue verrouillée) ; à droite AUTO, ou FIXÉE (clic : retour en auto)."""
        cur = view_now()
        x = PAD
        tabs = [("pets", L["tab_pets"]), ("combat", L["tab_combat"])] + ([("gather", L["tab_gather"])] if GATHER_READY else [])
        for key, label in tabs:
            item = cv.create_text(x, TABS_H / 2, text=label, fill=PEARL if cur == key else MIST, font=f_tab, anchor="w", tags=("tab", f"tab_{key}"))
            x0, _, x1, _ = cv.bbox(item)
            if cur == key:
                cv.create_line(x0, TABS_H - 2, x1, TABS_H - 2, fill={"gather": GOLD, "combat": ROSE}.get(key, AETHER), width=2)
            x = x1 + 14
        locked = tr.view_mode != "auto"
        mode = cv.create_text(W - PAD, TABS_H / 2, text=L["view_locked"] if locked else L["view_auto"], fill=MIST, font=f_tab,
                              anchor="e", tags=("tab", "tab_auto"))
        x0 = cv.bbox(mode)[0]
        dot = cv.create_oval(x0 - 10, TABS_H / 2 - 3, x0 - 4, TABS_H / 2 + 3, fill=MIST if locked else AETHER, outline="", tags=("tab", "tab_auto"))
        tipped(cv, tips, [mode, dot], L["tip_view_locked"] if locked else L["tip_view_auto"], underline=False, ask=False)
        cv.create_line(0, TABS_H, W, TABS_H, fill=RIM)

    def draw_side_line(y, label, value, ratio, color, tip=None):
        """L'autre vue en une ligne : libellé (avec son infobulle), barre fine, valeur."""
        cv.create_line(PAD, y + 4, W - PAD, y + 4, fill=RIM)
        cy = y + 18
        label_id = cv.create_text(PAD, cy, text=label, fill=PEARL, font=f_cap, anchor="w")
        if tip:
            tipped(cv, tips, label_id, tip)
        value_id = cv.create_text(W - PAD, cy, text=value, fill=color, font=f_num, anchor="e")
        if ratio is not None:
            x0 = PAD + f_cap_font.measure(label) + 10
            x1 = cv.bbox(value_id)[0] - 10
            if x1 - x0 > 20:
                draw_line_bar(x0, cy - 2, x1 - x0, 4, ratio, color)
        return cy + 12

    def draw_line_bar(x, y, w, h, p, color):
        def paint(d):
            d.rounded_rectangle((0, 0, w * SS, h * SS), radius=h * SS / 2, fill=rgba(RIM))
            if p > 0:
                d.rounded_rectangle((0, 0, max(w * p, h) * SS, h * SS), radius=h * SS / 2, fill=rgba(color))
        img = smooth(("lbar", int(w), h, round(p, 3), color, RIM), int(w), h, paint)
        cv.create_image(x, y, image=img, anchor="nw")

    def next_reset():
        """Prochain reset quotidien (07:00 UTC), en secondes depuis l'époque."""
        return (int((time.time() - DAILY_RESET_H * 3600) // 86400) + 1) * 86400 + DAILY_RESET_H * 3600

    # ---- vue Combat (compteur de dégâts en direct, comme un DPS meter)
    classes, skill_names, icon_names = load_skills()
    icons = SkillIcons(icon_names)
    class_icons = ClassIcons()
    decimal = "," if (tr.ui_lang or ui_language()) in ("fr", "ru") else "."
    PW = 470  # largeur de la fenêtre de détail d'un joueur, colonnes compactes (PW_FULL : toutes)

    def view_now():
        """Vue affichée : celle verrouillée d'un clic, sinon Combat pendant un combat de boss (un familier gagné pendant le
        combat est compté sans prendre la place), sinon la dernière activité (monstres ou récolte)."""
        ready = lambda v: v if v != "gather" or GATHER_READY else "pets"
        if tr.view_mode != "auto":
            return ready(tr.view_mode)
        if LIVE.showing():
            return "combat"
        return ready(tr.auto_view)

    def short(n):
        """1 922 678 → « 1,92 M », 27 272 → « 27,3 k »."""
        if n >= 1e6:
            return f"{n / 1e6:.2f} M".replace(".", decimal)
        if n >= 1e4:
            return f"{n / 1e3:.1f} k".replace(".", decimal)
        return kfmt(int(n))

    def player_label(who, number, name=None):
        if who == "me":
            return tr.char or FIGHTS.name or L["you"]
        if name:
            return name
        cls, n = number or (0, 0)
        return f"{classes.get(cls, L['player'])} {n}"

    f_cb_name = tkfont.Font(family=NUM_M, size=10)  # tableau de combat : police compacte, comme NotMeter
    f_cb_val = (NUM, 10)

    def draw_combat(hero):
        """Vue Combat, compacte comme NotMeter : une ligne d'en-tête (cible, durée, total et DPS du groupe, ≡ historique),
        les noms des colonnes (survol : ce qu'elles comptent), puis une ligne par joueur (barre à la couleur de sa classe,
        nom, puissance de combat, colonnes choisies), toi toujours visible ; clic sur une ligne : ses sorts et ses dégâts.
        En bas, le dernier familier en une ligne."""
        b = LIVE.board()
        y = PAD - 4
        hist_id = cv.create_text(W - PAD, y + 9, text=L["hist_icon"], fill=AETHER, font=f_cap, anchor="e", tags=("hist",))
        tipped(cv, tips, hist_id, L["tip_hist_link"], underline=False, ask=False)
        if not b or not b["players"]:
            cv.create_text(PAD, y + 12, text=L["combat_none"], fill=PEARL, font=f_row_name, anchor="w")
            hint = cv.create_text(PAD, y + 24, text=L["combat_none_hint"], fill=MIST, font=f_cap, anchor="nw", width=W - 2 * PAD)
            y = cv.bbox(hint)[3] + 8
        else:
            colors = tr.combat["colors"]
            total, dur = b["total"], b["duration"]
            title = L["combat_done"] if b["ended"] else boss_title(b["code"], L)
            head = cv.create_text(PAD, y + 9, text=title.upper(), fill=MIST if b["ended"] else PEARL, font=f_tab, anchor="w")
            cv.create_text(cv.bbox(head)[2] + 8, y + 9, text=f"{int(dur) // 60}:{int(dur) % 60:02d}",
                           fill=MIST if b["ended"] else colors["time"], font=f_tab, anchor="w")
            # ⧉ : le tableau en image dans le presse-papiers (Ctrl+V dans Discord)
            copy_id = cv.create_text(cv.bbox(hist_id)[0] - 14, y + 9, text="⧉", fill=MIST, font=f_tab, anchor="e", tags=("copy",))
            tipped(cv, tips, copy_id, L["tip_copy"], underline=False, ask=False)
            tipped(cv, tips, cv.create_text(cv.bbox(copy_id)[0] - 10, y + 9, text=L["combat_sub"].format(total=short(total), dps=short(total / dur)),
                                            fill=MIST, font=f_cap, anchor="e"), L["tip_combat_total"])
            if tr.combat.get("raid"):  # mode raid compact : une ligne fine par joueur
                y = raid_rows(cv, W, y + 20, b, "prow") + 2
            else:
                y = board_rows(cv, W, y + 20, b, tr.combat["rows"], "prow", t=tips) + 2
            # Rappel des sorts prêts (option, lu par live_tick) : sa place reste prise tout le combat, l'overlay ne saute pas.
            if ready_line["v"] is not None and not b["ended"]:
                if ready_line["v"]:
                    text = fit(L["ready_line"].format(names=" · ".join(ready_line["v"])), f_cb_name, W - 2 * PAD)
                    tipped(cv, tips, cv.create_text(PAD, y + 9, text=text, fill=GOLD, font=f_cb_name, anchor="w"), L["tip_ready"], underline=False)
                y += 18
            # Alerte de perte d'aggro (option) : même principe, sa place reste prise pendant le combat.
            if aggro_line["v"] is not None and not b["ended"]:
                if aggro_line["v"]:
                    text = fit(L["aggro_line"].format(who=aggro_line["v"]), f_cb_name, W - 2 * PAD)
                    tipped(cv, tips, cv.create_text(PAD, y + 9, text=text, fill=ROSE, font=f_cb_name, anchor="w"), L["tip_aggro"], underline=False)
                y += 18
        if hero is not None:  # le familier gagné pendant le combat est compté, sans prendre la place du tableau
            lvl, pts, need, extra = tr.view(hero)
            y = draw_side_line(y, fit(f"{L['pet_line']} · {tr.name(hero)}", f_cap_font, 210),
                               L["maxed_short"] if need is None else f"{pts} / {need}", None, DONE if need is None else AETHER)
        draw_footer(y)

    def contribution(b):
        """Contribution d'un tableau : (libellé court, libellé du détail, texte de l'infobulle, fonction dégâts -> « 5,4 % »).
        Part des dégâts du groupe, ou, comme NotMeter réglé sur « BossMaxHp », % des PV max du boss (lus à son
        apparition ; sans eux, ou sur un mannequin qui se régénère, la part du groupe). La même partout : tableau, détail."""
        boss_hp = b.get("max_hp") if tr.combat["share_basis"] == "boss" and b["code"] not in TRAINING_DUMMIES else None
        if boss_hp:
            return (L["c_lbl_share_boss"], L["p_share_boss"], L["tip_col_share_boss"].format(hp=short(boss_hp)),
                    lambda d: f"{100 * d / boss_hp:.1f} %".replace(".", decimal))
        return (L["c_lbl_share_group"], L["p_share"], L["tip_col_share_group"], lambda d: f"{round(100 * d / max(b['total'], 1))} %")

    def board_rows(c, width, y, b, rows, prefix, me_label=None, t=None):
        """Les noms des colonnes (avec leur infobulle, sur les Tips t), puis les lignes des joueurs d'un tableau (combat en
        cours, ou de l'historique) sur le canevas c, de la largeur width ; renvoie le bas. Étiquettes prefix et
        prefix_<joueur> : le clic ouvre le détail."""
        cfg, colors = tr.combat, tr.combat["colors"]
        players, dur = b["players"], b["duration"]
        ranks = {who: i + 1 for i, (who, *_) in enumerate(players)}
        row_h = cfg["row_h"]
        shown = players[:rows]
        if all(who != "me" for who, *_ in shown):  # toi toujours visible, à ton rang
            me = next((p for p in players if p[0] == "me"), None)
            if me:
                shown = players[:rows - 1] + [me]
        top = max(players[0][1]["damage"], 1)
        share_lbl, _, share_tip, share = contribution(b)
        # Colonnes choisies (comme NotMeter : dégâts totaux, DPS, contribution), de gauche à droite, calées à droite.
        columns = [(key, w) for key, w in (("damage", 50), ("dps", 50), ("share", 40 if share_lbl == L["c_lbl_share_boss"] else 32)) if cfg[key]]
        labels = {"damage": (L["c_lbl_damage"], L["tip_col_damage"]), "dps": (L["c_lbl_dps"], L["tip_col_dps"]), "share": (share_lbl, share_tip)}
        x = width - PAD - 4
        for key, w in reversed(columns):
            item = c.create_text(x, y + 6, text=labels[key][0], fill=MIST, font=f_cap, anchor="e")
            if t:
                tipped(c, t, item, labels[key][1])
            x -= w
        # Emblème de la classe devant le nom (comme NotMeter), réglage ⋯ → Combat : la place du nom commence après lui.
        emblem = max(10, row_h - 7) if cfg.get("class_icons", True) else 0
        name_x = PAD + 20 + (emblem + 4 if emblem else 0)
        item = c.create_text(name_x, y + 6, text=L["c_lbl_player"], fill=MIST, font=f_cap, anchor="w")
        if t:
            tipped(c, t, item, L["tip_col_player"])
        y += 14
        now = time.time()
        for who, s, number, name, power in shown:
            tag = (prefix, f"{prefix}_{who}")
            mine = who == "me"
            # Combat en cours : un joueur qui ne frappe plus la cible depuis 10 s (sorti de portée, mort, occupé ailleurs)
            # passe en gris ; ses chiffres n'avancent plus, le serveur n'envoie que ce qui est près de toi.
            idle = now - s["last"]
            stale = not b.get("ended", True) and not mine and idle > STALE_SECONDS
            base = CLASS_COLORS.get(s["cls"], MIST) if cfg["class_colors"] else (AETHER if mine else MIST)
            if stale:
                base = mix(base, ABYSS, 0.5)
            # Barre sombre (les chiffres restent lisibles dessus) et liseré vif à gauche, à la couleur de la classe.
            c.create_rectangle(PAD, y + 1, PAD + max(3, (width - 2 * PAD) * s["damage"] / top), y + row_h - 1,
                               fill=mix(ABYSS, base, 0.3 if mine else 0.2), outline="", tags=tag)
            c.create_rectangle(PAD, y + 1, PAD + 3, y + row_h - 1, fill=base, outline="", tags=tag)
            cy = y + row_h / 2
            c.create_text(PAD + 7, cy, text=str(ranks[who]), fill=AETHER if mine else MIST, font=f_cap, anchor="w", tags=tag)
            values = {"damage": (short(s["damage"]) if cfg["damage_short"] else kfmt(int(s["damage"])), colors["damage"]),
                      "dps": (kfmt(int(s["damage"] / dur)) if cfg["dps_full"] else short(s["damage"] / dur), colors["dps"]),
                      "share": (share(s["damage"]), colors["share"])}
            x = width - PAD - 4
            for key, w in reversed(columns):
                text, color = values[key]
                c.create_text(x, cy, text=text, fill=MIST if stale else color, font=f_cb_val, anchor="e", tags=tag)
                x -= w
            power_txt = kfmt(power) if cfg["power"] and power else ""
            if emblem:
                img = class_icons.get(s["cls"], emblem, base if cfg["class_colors"] else (MIST if stale else PEARL))
                if img is not None:
                    c.create_image(PAD + 18, cy, image=img, anchor="w", tags=tag)
            room = x - name_x - 6 - (f_cap_font.measure(power_txt) + 6 if power_txt else 0)
            text = me_label if mine and me_label else player_label(who, number, name)
            label = c.create_text(name_x, cy, text=fit(text, f_cb_name, max(40, room)), fill=MIST if stale else PEARL, font=f_cb_name, anchor="w", tags=tag)
            if stale and t:
                tipped(c, t, label, L["tip_stale"].format(n=int(idle)))
            if power_txt:
                c.create_text(c.bbox(label)[2] + 6, cy + 1, text=power_txt, fill=MIST if stale else colors["power"], font=f_cap, anchor="w", tags=tag)
            y += row_h
        return y

    def raid_rows(c, width, y, b, prefix):
        """Mode raid compact (option ⋯ → Combat, coupée par défaut), pour les groupes nombreux : une ligne fine par joueur
        (RAID_ROWS au plus, toi toujours), rien que sa barre à la couleur de sa classe, son nom et son DPS, sans noms de
        colonnes ni puissance ; renvoie le bas. Étiquettes prefix et prefix_<joueur> : le clic ouvre le détail."""
        players, dur = b["players"], b["duration"]
        shown = players[:RAID_ROWS]
        if all(who != "me" for who, *_ in shown):  # toi toujours visible
            me = next((p for p in players if p[0] == "me"), None)
            if me:
                shown = players[:RAID_ROWS - 1] + [me]
        top = max(players[0][1]["damage"], 1)
        now = time.time()
        for who, s, number, name, power in shown:
            tag = (prefix, f"{prefix}_{who}")
            mine = who == "me"
            stale = not b.get("ended", True) and not mine and now - s["last"] > STALE_SECONDS
            base = CLASS_COLORS.get(s["cls"], MIST) if tr.combat["class_colors"] else (AETHER if mine else MIST)
            if stale:
                base = mix(base, ABYSS, 0.5)
            c.create_rectangle(PAD, y + 1, PAD + max(3, (width - 2 * PAD) * s["damage"] / top), y + RAID_ROW_H - 1,
                               fill=mix(ABYSS, base, 0.45 if mine else 0.35), outline="", tags=tag)
            cy = y + RAID_ROW_H / 2
            value = c.create_text(width - PAD - 3, cy, text=short(s["damage"] / dur), fill=MIST if stale else PEARL, font=f_cap, anchor="e", tags=tag)
            room = c.bbox(value)[0] - (PAD + 4) - 6
            c.create_text(PAD + 4, cy, text=fit(player_label(who, number, name), f_cap_font, max(30, room)),
                          fill=MIST if stale else AETHER if mine else PEARL, font=f_cap, anchor="w", tags=tag)
            y += RAID_ROW_H
        return y

    pil_fonts = {}

    def pil_font(size, bold=False):
        """Police du tableau en image : Segoe UI (celle de Windows), semi-grasse pour les chiffres ; gardée par taille."""
        key = (size, bold)
        if key not in pil_fonts:
            from PIL import ImageFont
            font = None
            for name in (("seguisb.ttf", "segoeuib.ttf") if bold else ()) + ("segoeui.ttf", "arial.ttf"):
                try:
                    font = ImageFont.truetype(name, size)
                    break
                except OSError:
                    continue
            pil_fonts[key] = font or ImageFont.load_default(size)
        return pil_fonts[key]

    def board_image(b, me_label=None, at=None):
        """Le tableau d'un combat (en cours, fini, ou de l'historique) dessiné en image, pour le partager (Discord…) : la
        cible et sa durée, le total et le DPS du groupe, puis chaque joueur (24 au plus, toi toujours) avec sa barre à la
        couleur de sa classe, son rang, son nom, sa puissance, ses dégâts, son DPS et sa contribution ; couleurs du thème."""
        from PIL import Image, ImageDraw
        colors = tr.combat["colors"]
        dur, total = b["duration"], b["total"]
        players = b["players"][:24]
        if all(p[0] != "me" for p in players):
            me = next((p for p in b["players"] if p[0] == "me"), None)
            if me:
                players = players[:23] + [me]
        ranks = {who: i + 1 for i, (who, *_) in enumerate(b["players"])}
        top = max(b["players"][0][1]["damage"], 1)
        share_lbl, _, _, share = contribution(b)
        IW, P, RH, HEAD = 640, 22, 34, 100
        ih = HEAD + len(players) * RH + 36
        im = Image.new("RGB", (IW, ih), ABYSS)
        d = ImageDraw.Draw(im)
        f_title, f_name, f_val, f_small = pil_font(22, True), pil_font(18), pil_font(18, True), pil_font(14)

        def text(xy, s, font, fill, anchor="la"):
            d.text(xy, s.replace("\u202f", " "), fill=fill, font=font, anchor=anchor)  # espace fine : pas dans toutes les polices

        def fit_px(s, font, width):
            s = s.replace("\u202f", " ")
            if d.textlength(s, font=font) <= width:
                return s
            while s and d.textlength(s + "…", font=font) > width:
                s = s[:-1]
            return s + "…"

        kind = boss_title(b["code"], L)
        text((P, P), f"{kind.upper()}  {int(dur) // 60}:{int(dur) % 60:02d}", f_title, PEARL)
        text((IW - P, P + 4), time.strftime("%d/%m/%Y %H:%M", time.localtime(at or time.time())), f_small, MIST, "ra")
        text((P, P + 32), L["combat_sub"].format(total=short(total), dps=short(total / dur)) + " · "
             + plural(len(b["players"]), "hist_players"), f_small, MIST)
        widths = (110, 110, 90)  # dégâts, DPS, contribution (de gauche à droite, calés à droite)
        y = HEAD - 12
        x = IW - P - 6
        for label, w in zip(reversed((L["c_lbl_damage"], L["c_lbl_dps"], share_lbl)), reversed(widths)):
            text((x, y), label, f_small, MIST, "rm")
            x -= w
        emblem = 22 if tr.combat.get("class_icons", True) else 0  # emblème de la classe devant le nom, comme dans l'overlay
        nx = P + 38 + (emblem + 8 if emblem else 0)
        text((nx, y), L["c_lbl_player"], f_small, MIST, "lm")
        y = HEAD
        for who, s, number, name, power in players:
            mine = who == "me"
            base = CLASS_COLORS.get(s["cls"], MIST) if tr.combat["class_colors"] else (AETHER if mine else MIST)
            d.rectangle((P, y + 2, P + max(6, (IW - 2 * P) * s["damage"] / top), y + RH - 3), fill=mix(ABYSS, base, 0.3 if mine else 0.2))
            d.rectangle((P, y + 2, P + 4, y + RH - 3), fill=base)
            cy = y + RH / 2
            text((P + 12, cy), str(ranks[who]), f_small, AETHER if mine else MIST, "lm")
            values = ((short(s["damage"]), colors["damage"]), (kfmt(int(s["damage"] / dur)), colors["dps"]), (share(s["damage"]), colors["share"]))
            x = IW - P - 6
            for (value, color), w in zip(reversed(values), reversed(widths)):
                text((x, cy), value, f_val, color, "rm")
                x -= w
            power_txt = kfmt(power).replace("\u202f", " ") if power else ""
            if emblem and (emb_img := class_icons._image(s["cls"], emblem, base if tr.combat["class_colors"] else PEARL)) is not None:
                im.paste(emb_img, (P + 36, int(cy - emblem / 2)), emb_img)
            room = x - nx - 10 - (d.textlength(power_txt, font=f_small) + 10 if power_txt else 0)
            label = fit_px(me_label if mine and me_label else player_label(who, number, name), f_name, max(60, room))
            text((nx, cy), label, f_name, PEARL, "lm")
            if power_txt:
                text((nx + d.textlength(label, font=f_name) + 10, cy + 1), power_txt, f_small, colors["power"], "lm")
            y += RH
        text((IW - P, ih - 18), f"{APP_NAME} {VERSION}", f_small, MIST, "rm")
        d.rectangle((0, 0, IW - 1, ih - 1), outline=RIM)
        return im

    def say(key, secs=6):
        """Un message de quelques secondes en bas de l'overlay."""
        info_state["v"] = (key, time.time() + secs)
        root.after(int(secs * 1000) + 200, draw)
        draw()

    def copy_board(snap=None):
        """Le tableau du combat en image dans le presse-papiers (Ctrl+V dans Discord) : celui de la vue Combat, à défaut le
        dernier de l'historique ; snap : un combat de l'historique."""
        b = snap or LIVE.board()
        if not b or not b["players"]:
            with LIVE.lock:
                b = LIVE.history[0] if LIVE.history else None
        if not b or not b["players"]:
            say("board_none")
            return
        try:
            copy_image(board_image(b, b.get("me"), b.get("t")))
        except Exception as e:
            log_rare("board-copy", "tableau en image :", repr(e))
            say("board_copy_fail")
            return
        say("board_copied")

    popups = {}
    f_pop_title = tkfont.Font(family=NUM, size=13)
    ICON = 18  # icônes des sorts dans le détail d'un joueur
    PW_FULL = 680  # largeur du détail avec toutes les colonnes (PW : sans)

    def pct(n, d):
        return f"{round(100 * n / max(d, 1))} %"

    def open_player(who, snap=None, at=None):
        """Détail d'un joueur, comme dans un DPS meter : ses chiffres clés et ses sorts sur le boss (icône officielle), mis à
        jour chaque seconde ; snap : un combat de l'historique au lieu du combat en cours. Compact par défaut (dégâts, DPS,
        contribution, critique, coup max, durée ; par sort : coups, dégâts, %, critique, max) ; « + colonnes » ajoute
        utilisations, de dos, parfaits, puissants, multiples et moyenne (choix gardé). Le survol d'un sort donne tout son
        détail. Fenêtre sans cadre Windows, à l'image de l'overlay : on la déplace par n'importe où, × ou Échap la ferme."""
        for gone in [k for k, w in popups.items() if not w.winfo_exists()]:  # fenêtres fermées : on n'en garde rien
            del popups[gone]
        key = (who, id(snap))
        old = popups.get(key)
        if old is not None:
            old.lift()
            return
        win = tk.Toplevel(root)
        win.title(APP_NAME)
        win.overrideredirect(True)
        win.configure(bg=ABYSS)
        win.attributes("-topmost", True)
        win.attributes("-alpha", opacity["v"])
        x0, y0 = at or (root.winfo_x() + W + 8, root.winfo_y())
        win.geometry(f"+{max(0, min(x0, win.winfo_screenwidth() - PW_FULL - 8))}+{y0}")  # toujours dans l'écran
        pc = tk.Canvas(win, width=PW, height=120, bg=ABYSS, highlightthickness=0)
        pc.pack()
        pt = Tips(pc, tip_colors, f_tip, on_shown=tips_seen)
        pc.tag_bind("tipq", "<Enter>", lambda e: pc.config(cursor="question_arrow"))
        pc.tag_bind("tipq", "<Leave>", lambda e: pc.config(cursor=""))
        pc.tag_bind("more", "<Enter>", lambda e: pc.config(cursor="hand2"))
        pc.tag_bind("more", "<Leave>", lambda e: pc.config(cursor=""))
        popups[key] = win
        grab = {}

        def press(e):
            grab.update(x=e.x_root - win.winfo_x(), y=e.y_root - win.winfo_y(), moved=False)

        def move(e):
            grab["moved"] = True
            win.geometry(f"+{e.x_root - grab['x']}+{e.y_root - grab['y']}")

        def release(e):
            if grab.get("moved"):
                return
            tags = {t for i in pc.find_overlapping(e.x - 6, e.y - 6, e.x + 6, e.y + 6) for t in pc.gettags(i)}
            if "close" in tags:
                win.destroy()
            elif "more" in tags:  # + colonnes / − colonnes
                tr.detail_full = not tr.detail_full
                dirty["v"] = True
                render()
        pc.bind("<ButtonPress-1>", press)
        pc.bind("<B1-Motion>", move)
        pc.bind("<ButtonRelease-1>", release)
        win.bind("<Escape>", lambda e: win.destroy())
        win.after(60, win.focus_force)  # sans cadre, la fenêtre ne prend pas le clavier d'elle-même (Échap)

        def render():
            if not win.winfo_exists():
                return
            full = tr.detail_full
            pw = PW_FULL if full else PW
            b = snap or LIVE.board()
            row = next((p for p in b["players"] if p[0] == who), None) if b else None
            pc.delete("all")
            pt.clear()
            pc.config(width=pw)
            tipped(pc, pt, pc.create_text(pw - 12, 14, text="×", fill=MIST, font=f_mid, tags=("close",)), L["tip_close"], underline=False, ask=False)
            y = 12
            if row is None:
                pc.create_text(14, y + 8, text=L["combat_gone"], fill=MIST, font=f_cap, anchor="w")
                y += 30
            else:
                _, s, number, name, power = row
                dur, colors = b["duration"], tr.combat["colors"]
                _, share_lbl, share_tip, share = contribution(b)
                tint = CLASS_COLORS.get(s["cls"], AETHER)
                pc.create_rectangle(0, 0, pw, 3, fill=tint, outline="")  # la couleur de sa classe, en haut
                label = (snap.get("me") or player_label(who, number, name)) if snap and who == "me" else player_label(who, number, name)
                pc.create_text(14, y + 9, text=label, fill=PEARL, font=f_pop_title, anchor="w")
                sub = classes.get(s["cls"], "") + (f" · {L['p_power']} {kfmt(power)}" if power else "")
                pc.create_text(14, y + 27, text=sub, fill=MIST, font=f_cap, anchor="w")
                y += 42
                hits_n = s["hits"]
                rates = L["tip_rates"].format(back=pct(s.get("back", 0), hits_n), perfect=pct(s.get("perfect", 0), hits_n),
                                              powerful=pct(s.get("powerful", 0), hits_n), multi=pct(s.get("multi", 0), hits_n))
                # Les chiffres clés sur une ligne : libellé (souligné : son infobulle) au-dessus, valeur en dessous.
                kpis = [(L["p_damage"], short(s["damage"]), PEARL, L["tip_k_damage"]),
                        (L["p_dps"], short(s["damage"] / dur), colors["dps"], L["tip_col_dps"]),
                        (share_lbl, share(s["damage"]), colors["share"], share_tip),
                        (L["p_crit"], pct(s["crits"], hits_n), PEARL, L["tip_k_crit"] + ("" if full else "\n" + rates))]
                if full:
                    kpis += [(L["p_back"], pct(s.get("back", 0), hits_n), PEARL, L["tip_k_back"]),
                             (L["p_perfect"], pct(s.get("perfect", 0), hits_n), PEARL, L["tip_k_perfect"]),
                             (L["p_powerful"], pct(s.get("powerful", 0), hits_n), PEARL, L["tip_k_powerful"]),
                             (L["p_multi"], pct(s.get("multi", 0), hits_n), PEARL, L["tip_k_multi"])]
                max_hit = max([s.get("max_hit", 0)] + [k["max"] for k in s["skills"].values()])  # max_hit : historique allégé
                kpis += [(L["p_max_hit"], short(max_hit), PEARL, L["tip_k_max"]),
                         (L["p_time"], f"{int(dur) // 60}:{int(dur) % 60:02d}", colors["time"], L["tip_k_time"])]
                col = (pw - 28) / len(kpis)
                for i, (k, v, c, tip) in enumerate(kpis):
                    x = 14 + i * col
                    tipped(pc, pt, pc.create_text(x, y, text=k.upper(), fill=MIST, font=f_cap, anchor="nw"), tip)
                    pc.create_text(x, y + 13, text=v, fill=c, font=f_cb_val, anchor="nw")
                y += 38
                pc.create_line(14, y, pw - 14, y, fill=RIM)
                y += 10
                # Colonnes : compactes, ou toutes (+ colonnes). (libellé, clé, x depuis la droite, infobulle)
                if full:
                    spec = [(L["p_hits"], "hits", 444, L["tip_c_hits"]), (L["p_casts"], "casts", 404, L["tip_c_casts"]),
                            (L["p_damage"], "damage", 350, L["tip_k_damage"]), ("%", "share", 310, L["tip_c_share"]),
                            (L["p_crit_s"], "crits", 266, L["tip_k_crit"]), (L["p_back"], "back", 224, L["tip_k_back"]),
                            (L["p_perfect_s"], "perfect", 180, L["tip_k_perfect"]), (L["p_powerful_s"], "powerful", 136, L["tip_k_powerful"]),
                            (L["p_multi_s"], "multi", 98, L["tip_k_multi"]), (L["p_avg"], "avg", 58, L["tip_c_avg"]),
                            (L["p_max"], "max", 14, L["tip_c_max"])]
                else:
                    spec = [(L["p_hits"], "hits", 214, L["tip_c_hits"]), (L["p_damage"], "damage", 152, L["tip_k_damage"]),
                            ("%", "share", 110, L["tip_c_share"]), (L["p_crit_s"], "crits", 60, L["tip_k_crit"]),
                            (L["p_max"], "max", 14, L["tip_c_max"])]
                head = pc.create_text(14 + ICON + 6, y, text=L["p_skill"].upper(), fill=MIST, font=f_cap, anchor="w")
                tipped(pc, pt, head, L["tip_c_skill"])
                for label_txt, _, dx, tip in spec:
                    tipped(pc, pt, pc.create_text(pw - dx, y, text=label_txt.upper(), fill=MIST, font=f_cap, anchor="e"), tip)
                link = pc.create_text(pc.bbox(head)[2] + 12, y, text=L["p_less"] if full else L["p_more"], fill=AETHER, font=f_cap,
                                      anchor="w", tags=("more",))
                tipped(pc, pt, link, L["tip_more"], underline=False, ask=False)
                y += 10
                skills = sorted(s["skills"].items(), key=lambda kv: -kv[1]["damage"])[:16]
                best = max((k["damage"] for _, k in skills), default=1) or 1
                name_w = pw - spec[0][2] - 36 - (14 + ICON + 6)
                for code, k in skills:
                    cy = y + 12
                    img = icons.get(code, ICON)
                    if img:
                        pc.create_image(14, cy, image=img, anchor="w")
                    else:  # pas d'icône (enchaînement absent de l'armurerie, invocations, ou en cours de téléchargement)
                        pc.create_rectangle(14, cy - ICON / 2, 14 + ICON, cy + ICON / 2, fill=mix(ABYSS, tint, 0.35), outline="")
                    known = code in skill_names or code == 0
                    label = L["p_summons"] if code == 0 else skill_names[code] if known else f"{L['p_unknown']} · {code}"
                    x0 = 14 + ICON + 6
                    name_id = pc.create_text(x0, cy - 1, text=fit(label, f_cb_name, name_w), fill=PEARL if known else MIST, font=f_cb_name, anchor="w")
                    # part de ses dégâts : une barre fine sous le nom, à la couleur de sa classe
                    pc.create_rectangle(x0, cy + 8, x0 + max(2, name_w * k["damage"] / best), cy + 10, fill=tint, outline="")
                    n = k["hits"]
                    values = {"hits": kfmt(n), "casts": kfmt(k["casts"]) if k.get("casts") else "—", "damage": short(k["damage"]),
                              "share": pct(k["damage"], s["damage"]), "crits": pct(k["crits"], n), "back": pct(k.get("back", 0), n),
                              "perfect": pct(k.get("perfect", 0), n), "powerful": pct(k.get("powerful", 0), n), "multi": pct(k.get("multi", 0), n),
                              "avg": short(k["damage"] / max(n, 1)), "max": short(k["max"])}
                    cells = [pc.create_text(pw - dx, cy, text=values[key], fill=colors["share"] if key == "share" else MIST if key == "casts" else PEARL,
                                            font=f_cb_val, anchor="e") for _, key, dx, _ in spec]
                    # Survol d'un sort : tout son détail, même en vue compacte (et ce qu'est un sort inconnu ou les invocations).
                    about = L["p_summons_tip"] + "\n" if code == 0 else "" if known else L["tip_unknown"] + "\n"
                    detail = L["tip_skill"].format(name=label, hits=kfmt(n), casts=kfmt(k.get("casts", 0)), damage=short(k["damage"]),
                                                   crit=values["crits"], back=values["back"], perfect=values["perfect"],
                                                   powerful=values["powerful"], multi=values["multi"], avg=values["avg"], max=values["max"])
                    row_bg = pc.create_rectangle(10, cy - 11, pw - 10, cy + 12, fill="", outline="")
                    tipped(pc, pt, [row_bg, name_id, *cells], about + detail, underline=False)
                    y += 24
            y += 8
            pc.create_rectangle(0, 0, pw - 1, y - 1, outline=RIM)
            pc.config(height=y)

        def tick():
            if win.winfo_exists():
                render()
                if snap is None:
                    win.after(1000, tick)
        tick()

    HW, HIST_ROWS = 440, 12  # fenêtre Historique : largeur, combats visibles à la fois (molette pour les autres)
    hist = {"win": None}

    def open_history():
        """Historique des combats, comme le livre de NotMeter : les combats finis (boss, mannequin, groupe), du plus récent
        au plus ancien ; clic sur un combat : son tableau ; clic sur un joueur : son détail. Sans cadre, comme l'overlay ;
        on la déplace par n'importe où, × ou Échap la ferme."""
        if hist["win"] is not None and hist["win"].winfo_exists():
            hist["win"].lift()
            return
        win = tk.Toplevel(root)
        win.title(APP_NAME)
        win.overrideredirect(True)
        win.configure(bg=ABYSS)
        win.attributes("-topmost", True)
        win.attributes("-alpha", opacity["v"])
        win.geometry(f"+{max(0, min(root.winfo_x() + W + 8, win.winfo_screenwidth() - HW - 8))}+{root.winfo_y()}")
        hc = tk.Canvas(win, width=HW, height=120, bg=ABYSS, highlightthickness=0)
        hc.pack()
        ht = Tips(hc, tip_colors, f_tip, on_shown=tips_seen)
        hc.tag_bind("tipq", "<Enter>", lambda e: hc.config(cursor="question_arrow"))
        hc.tag_bind("tipq", "<Leave>", lambda e: hc.config(cursor=""))
        win.after(60, win.focus_force)  # sans cadre, la fenêtre ne prend pas le clavier d'elle-même (Échap)
        hist["win"] = win
        view = {"fight": None, "top": 0}
        grab = {}

        def fights():
            with LIVE.lock:
                return list(LIVE.history)

        def press(e):
            grab.update(x=e.x_root - win.winfo_x(), y=e.y_root - win.winfo_y(), moved=False)

        def move(e):
            grab["moved"] = True
            win.geometry(f"+{e.x_root - grab['x']}+{e.y_root - grab['y']}")

        def release(e):
            if grab.get("moved"):
                return
            tags = {t for i in hc.find_overlapping(e.x, e.y, e.x, e.y) for t in hc.gettags(i)}
            tags |= {t for i in hc.find_overlapping(e.x - 6, e.y - 6, e.x + 6, e.y + 6) for t in hc.gettags(i) if t in ("close", "back")}
            if "close" in tags:
                win.destroy()
            elif "hcopy" in tags and view["fight"] is not None:  # ce combat en image dans le presse-papiers
                copy_board(view["fight"])
            elif "back" in tags:
                view["fight"] = None
                render()
            elif (pick := next((t for t in tags if t.startswith("hfight_")), None)) is not None:
                view["fight"] = fights()[int(pick[7:])]
                render()
            elif view["fight"] is not None and (row := next((t for t in tags if t.startswith("hrow_")), None)) is not None:
                open_player("me" if row[5:] == "me" else int(row[5:]), view["fight"], at=(win.winfo_x() + HW + 8, win.winfo_y()))

        def wheel(e):
            if view["fight"] is None:
                view["top"] = max(0, min(len(fights()) - HIST_ROWS, view["top"] - (1 if e.delta > 0 else -1)))
                render()
        hc.bind("<ButtonPress-1>", press)
        hc.bind("<B1-Motion>", move)
        hc.bind("<ButtonRelease-1>", release)
        hc.bind("<MouseWheel>", wheel)
        win.bind("<Escape>", lambda e: win.destroy())
        for t in ("hfight", "hrow", "back", "hcopy"):
            hc.tag_bind(t, "<Enter>", lambda e: hc.config(cursor="hand2"))
            hc.tag_bind(t, "<Leave>", lambda e: hc.config(cursor=""))

        def kind(snap):
            return boss_title(snap["code"], L)

        def clock(seconds):
            return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"

        def render():
            if not win.winfo_exists():
                return
            hc.delete("all")
            ht.clear()
            tipped(hc, ht, hc.create_text(HW - 12, 14, text="×", fill=MIST, font=f_mid, tags=("close",)), L["tip_close"], underline=False, ask=False)
            y = 12
            snap = view["fight"]
            if snap is None:
                hc.create_text(14, y + 8, text=L["hist_title"], fill=PEARL, font=f_tab, anchor="w")
                hc.create_text(14, y + 24, text=L["hist_hint"], fill=MIST, font=f_cap, anchor="w")
                tipped(hc, ht, hc.create_text(HW - 16, y + 24, text=L["hist_dps"], fill=MIST, font=f_cap, anchor="e"), L["tip_hist_dps"])
                y += 38
                all_fights = fights()
                if not all_fights:
                    note = hc.create_text(14, y + 4, text=L["hist_empty"], fill=MIST, font=f_cap, anchor="nw", width=HW - 28)
                    y = hc.bbox(note)[3] + 10
                for i, f in list(enumerate(all_fights))[view["top"]:view["top"] + HIST_ROWS]:
                    tag = ("hfight", f"hfight_{i}")
                    me = next((p for p in f["players"] if p[0] == "me"), None)
                    dps = (me or f["players"][0])[1]["damage"] / f["duration"]
                    hc.create_rectangle(10, y, HW - 10, y + 26, fill=mix(ABYSS, RIM, 0.5 if i % 2 else 0.25), outline="", tags=tag)
                    hc.create_text(16, y + 13, text=time.strftime("%d/%m %H:%M", time.localtime(f["t"])), fill=MIST, font=f_cap, anchor="w", tags=tag)
                    hc.create_text(92, y + 13, text=f"{kind(f)} · {clock(f['duration'])}", fill=PEARL, font=f_cb_name, anchor="w", tags=tag)
                    hc.create_text(HW - 120, y + 13, text=plural(len(f["players"]), "hist_players"), fill=MIST, font=f_cap, anchor="e", tags=tag)
                    hc.create_text(HW - 16, y + 13, text=f"{kfmt(int(dps))}/s", fill=tr.combat["colors"]["dps"], font=f_cb_val, anchor="e", tags=tag)
                    y += 28
            else:
                hc.create_text(14, y + 8, text=L["hist_back"], fill=AETHER, font=f_cap, anchor="w", tags=("back",))
                tipped(hc, ht, hc.create_text(HW - 36, 14, text="⧉", fill=MIST, font=f_tab, tags=("hcopy",)), L["tip_copy"], underline=False, ask=False)
                y += 24
                head = hc.create_text(14, y + 8, text=f"{kind(snap).upper()}  {clock(snap['duration'])}", fill=PEARL, font=f_tab, anchor="w")
                hc.create_text(hc.bbox(head)[2] + 10, y + 8, text=time.strftime("%d/%m %H:%M", time.localtime(snap["t"])), fill=MIST, font=f_cap, anchor="w")
                hc.create_text(HW - PAD, y + 8, text=L["combat_sub"].format(total=short(snap["total"]), dps=short(snap["total"] / snap["duration"])),
                               fill=MIST, font=f_cap, anchor="e")
                y = board_rows(hc, HW, y + 20, snap, 12, "hrow", me_label=snap.get("me"), t=ht) + 6
            y += 6
            hc.create_rectangle(0, 0, HW - 1, y - 1, outline=RIM)
            hc.config(height=y)

        def tick():
            if win.winfo_exists():
                render()
                win.after(2000, tick)  # un combat qui se termine s'ajoute à la liste
        tick()

    live_seen = {"v": -1, "show": False}
    ready_line = {"v": None}  # rappel des sorts prêts : None hors combat (ou option coupée), sinon les noms à afficher
    aggro_line = {"v": None}  # alerte d'aggro : None hors combat (ou option coupée), "" sans perte, sinon qui le boss frappe

    def aggro_tick():
        """Alerte de perte d'aggro (option ⋯ → Affichage), avec la boucle de la vue Combat ; True si la ligne a changé."""
        who = None
        if tr.aggro_hint and visible["v"] and not hide["hidden"] and view_now() == "combat":
            who = LIVE.aggro_alert(time.time(), FIGHTS.me)
        if who == aggro_line["v"]:
            return False
        aggro_line["v"] = who
        return True

    def ready_tick():
        """Rappel des sorts prêts (option ⋯ → Affichage), avec la boucle de la vue Combat : seulement sur cette vue, overlay
        visible et pendant un combat ; True si la ligne a changé."""
        names = None
        if tr.ready_hint and visible["v"] and not hide["hidden"] and view_now() == "combat":
            codes = FIGHTS.ready_skills(time.time())
            if codes is not None:
                names = [SKILL_COOLDOWNS[c][0] for c in codes[:READY_SHOWN]]
        if names == ready_line["v"]:
            return False
        ready_line["v"] = names
        return True

    def live_tick():
        """Deux fois par seconde : la vue Combat suit les coups comptés ; l'overlay reste visible pendant un combat."""
        LIVE.tick(time.time())
        showing = LIVE.showing()
        if showing:
            hide["last"] = time.time()
            set_hidden(False)
        changed = ready_tick()
        changed = aggro_tick() or changed
        if changed or LIVE.version != live_seen["v"] or showing != live_seen["show"]:
            switched = showing != live_seen["show"]
            live_seen.update(v=LIVE.version, show=showing)
            if switched or view_now() == "combat":
                draw()
        root.after(500, live_tick)

    # ---- auras de recharge (sorts choisis dans Aion 2 Builder → Compétences → Auras)
    AURA_KEY = "#010203"  # couleur rendue transparente : seules les icônes se voient
    AURA_GAP = 4          # entre deux icônes
    AURA_HEAD = 24        # bandeau « glisse, puis ✓ » pendant le placement
    aura = {"win": None, "canvas": None, "shown": False, "placing": False, "sig": None, "img": {}, "font": {}, "reload": 0.0,
            "name": None, "drag": {}, "missing": 0.0, "home": None, "u32": None}

    def aura_image(code, size, dim):
        """Icône du sort sur fond sombre (son bord ne se mélange pas à la couleur transparente), grisée et assombrie pendant
        la recharge ; None tant qu'elle n'est pas téléchargée (le téléchargement part alors)."""
        key = (code, size, dim)
        if key in aura["img"]:
            return aura["img"][key]
        stem = icon_names.get(code)
        path = os.path.join(icons.dir, stem + ".png") if stem else None
        if path is None or not os.path.exists(path):
            if stem:
                icons.get(code, size)
                aura["missing"] = time.time() + 2  # redessin dans 2 s : l'icône sera peut-être là
            return None
        try:
            from PIL import Image, ImageEnhance, ImageOps, ImageTk
            img = Image.new("RGBA", (size, size), (14, 14, 18, 255))
            img.alpha_composite(Image.open(path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS))
            img = img.convert("RGB")
            if dim:
                img = ImageEnhance.Brightness(ImageOps.grayscale(img).convert("RGB")).enhance(0.45)
            aura["img"][key] = ImageTk.PhotoImage(img)
        except Exception as e:
            log_rare(("aura", code), "icône d'aura", code, repr(e))
            aura["img"][key] = None
        return aura["img"][key]

    def aura_font(px):
        if px not in aura["font"]:
            aura["font"][px] = tkfont.Font(family=NUM, size=-px, weight="bold")
        return aura["font"][px]

    def aura_style(win, through):
        """Fenêtre d'outil qui ne prend jamais le focus du jeu ; verrouillée, elle laisse passer les clics vers lui."""
        try:
            import ctypes
            from ctypes import wintypes
            u32 = aura["u32"]
            if u32 is None:  # bibliothèque chargée à part : ses prototypes ne touchent pas ctypes.windll
                u32 = aura["u32"] = ctypes.WinDLL("user32")
                u32.GetParent.argtypes, u32.GetParent.restype = [wintypes.HWND], wintypes.HWND
                u32.GetWindowLongW.argtypes, u32.GetWindowLongW.restype = [wintypes.HWND, ctypes.c_int], ctypes.c_long
                u32.SetWindowLongW.argtypes, u32.SetWindowLongW.restype = [wintypes.HWND, ctypes.c_int, ctypes.c_long], ctypes.c_long
            hwnd = u32.GetParent(win.winfo_id()) or win.winfo_id()
            style = u32.GetWindowLongW(hwnd, -20) | 0x80000 | 0x80 | 0x08000000  # WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE
            u32.SetWindowLongW(hwnd, -20, style | 0x20 if through else style & ~0x20)  # WS_EX_TRANSPARENT : les clics passent
        except Exception as e:
            log_rare("aura-style", "auras, style de fenêtre :", repr(e))

    def aura_window():
        if aura["win"] is not None and aura["win"].winfo_exists():
            return aura["win"]
        win = aura["win"] = tk.Toplevel(root)
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-toolwindow", True)
        win.configure(bg=AURA_KEY)
        win.attributes("-transparentcolor", AURA_KEY)
        c = aura["canvas"] = tk.Canvas(win, bg=AURA_KEY, highlightthickness=0, bd=0)
        c.pack(fill="both", expand=True)
        c.bind("<ButtonPress-1>", aura_press)
        c.bind("<B1-Motion>", aura_move)
        c.bind("<ButtonRelease-1>", aura_release)
        aura["shown"] = False
        return win

    def aura_home(w):
        """Coin haut gauche de la rangée : choisi en la plaçant, sinon au-dessus de la barre de sorts (centre bas du jeu)."""
        if tr.auras_pos:
            return int(tr.auras_pos[0]), int(tr.auras_pos[1])
        if aura["home"] is None:
            try:
                game = find_game_window()
            except Exception:
                game = None
            aura["home"] = ((game[0] + game[2]) // 2, game[3] - 300) if game else (root.winfo_screenwidth() // 2, root.winfo_screenheight() - 360)
        return aura["home"][0] - w // 2, aura["home"][1]

    def aura_draw(conf, states, placing):
        size = conf["size"] if conf else 40
        head = AURA_HEAD if placing else 0
        row = len(states) * (size + AURA_GAP) - AURA_GAP if states else 0
        w = max(row, 330) if placing else row
        h = head + (size if states else 0)
        win = aura_window()
        c = aura["canvas"]
        c.delete("all")
        c.config(width=w, height=h)
        if placing:
            c.create_rectangle(0, 0, w - 1, head - 3, fill=ABYSS, outline=AETHER)
            c.create_text(8, head // 2 - 1, text=L["auras_place"] if states else L["auras_none"], fill=PEARL, font=f_cap, anchor="w")
            c.create_text(w - 9, head // 2 - 1, text="✓", fill=DONE, font=f_num, anchor="e", tags=("lock",))
        px = max(11, int(size * 0.42))
        for i, (code, name, left) in enumerate(states):
            x, y = i * (size + AURA_GAP), head
            ready = left <= 0 or placing
            if not ready and conf["hide"]:
                continue  # sa place reste : la rangée ne bouge pas
            c.create_rectangle(x, y, x + size - 1, y + size - 1, fill="#0e0e12", outline=DONE if ready else "#2a2a30", width=2)
            img = aura_image(code, size - 4, not ready)
            if img is not None:
                c.create_image(x + 2, y + 2, image=img, anchor="nw")
            else:  # icône pas encore là : les initiales du sort
                c.create_text(x + size // 2, y + size // 2, text="".join(p[0] for p in name.split()[:2]).upper() or "?",
                              fill=PEARL if ready else MIST, font=aura_font(max(10, size // 3)))
            if not ready:
                t = str(int(left) + (left % 1 > 0))
                c.create_text(x + size // 2 + 1, y + size // 2 + 1, text=t, fill="#000000", font=aura_font(px))
                c.create_text(x + size // 2, y + size // 2, text=t, fill="#ffffff", font=aura_font(px))
        x, y = aura_home(w)
        win.geometry(f"{max(w, 1)}x{max(h, 1)}+{x}+{y - head}")
        if not aura["shown"]:
            win.deiconify()
            win.update_idletasks()  # Tk pose son propre style à l'affichage : le nôtre passe après
            aura_style(win, not placing)
            aura["shown"] = True
        win.lift()

    def aura_hide():
        if aura["win"] is not None and aura["shown"]:
            aura["win"].withdraw()
            aura["shown"] = False
        aura["sig"] = None

    def aura_place(on):
        """Placement (⋯ → Affichage) : la rangée se montre, se déplace à la souris ; ✓ la verrouille (les clics passent)."""
        if not on and aura["win"] is not None and aura["shown"]:
            tr.auras_pos = [aura["win"].winfo_x(), aura["win"].winfo_y() + AURA_HEAD]
            dirty["v"] = True
        aura["placing"] = on
        aura["sig"] = None
        if aura["win"] is not None and aura["shown"]:
            aura_style(aura["win"], not on)
        aura_tick(reschedule=False)

    def aura_press(e):
        if "lock" in aura["canvas"].gettags("current"):
            return aura_place(False)
        if aura["placing"]:
            aura["drag"] = {"x": e.x_root - aura["win"].winfo_x(), "y": e.y_root - aura["win"].winfo_y()}

    def aura_move(e):
        d = aura["drag"]
        if d and aura["placing"]:
            aura["win"].geometry(f"+{e.x_root - d['x']}+{e.y_root - d['y']}")

    def aura_release(e):
        if aura["drag"] and aura["placing"]:
            tr.auras_pos = [aura["win"].winfo_x(), aura["win"].winfo_y() + AURA_HEAD]
            dirty["v"] = True
        aura["drag"] = {}

    def aura_tick(reschedule=True):
        """Auras : montrées pendant un combat, ou tant qu'un sort suivi recharge, ou pendant le placement ; redessinées
        seulement quand une seconde affichée change (6 fois par seconde au plus pendant une recharge, 2 sinon)."""
        now = time.time()
        delay = 500
        try:
            if now >= aura["reload"]:
                aura["reload"] = now + 2
                if AURAS.reload():
                    aura["sig"] = None
            name = FIGHTS.name
            if name != aura["name"]:
                aura["name"] = name
                AURAS.switch(name)
            conf = AURAS.config(name)
            states = AURAS.state(conf["skills"], now) if conf else []
            fight = FIGHTS.fight
            in_combat = fight is not None and now - fight["last"] <= FIGHT_GAP
            cooling = any(left > 0 for _, _, left in states)
            if aura["placing"] or (conf and (in_combat or cooling)):
                if aura["missing"] and now >= aura["missing"]:
                    aura["missing"], aura["sig"] = 0.0, None
                sig = (aura["placing"], conf and (conf["size"], conf["hide"]), tuple((code, int(left) + (left % 1 > 0)) for code, _, left in states),
                       tr.theme, tuple(tr.auras_pos or ()))
                if sig != aura["sig"]:
                    aura["sig"] = sig
                    aura_draw(conf, states, aura["placing"])
                delay = 150 if cooling else 500
            else:
                aura_hide()
        except Exception as e:
            log_rare("aura-tick", "auras :", repr(e))
        if reschedule:
            root.after(delay, aura_tick)

    def draw_gather(hero):
        """Vue Récolte : récoltes du jour (compteur du jeu, ratées comprises) sur le plafond (alerte dès 90 %), ressources
        récoltées (nom d'après GATHER_ITEMS), par serveur ; en bas, le dernier familier en une ligne."""
        entry, cap = tr.gather_entry(), GATHER_CAP
        count = entry["count"]
        full, near = count >= cap, count >= cap * GATHER_NEAR
        color = ROSE if near else GOLD
        reset = next_reset()
        reset_at = time.strftime("%H:%M", time.localtime(reset))
        y = PAD
        cv.create_text(PAD, y + 10, text=L["gather_full_title"] if full else L["gather_title"], fill=PEARL, font=f_hero_name, anchor="w")
        cap_id = cv.create_text(W - PAD, y + 12, text=f" / {kfmt(cap)}", fill=MIST, font=f_num, anchor="e")
        tipped(cv, tips, cv.create_text(cv.bbox(cap_id)[0], y + 10, text=kfmt(int(count)), fill=color, font=f_big, anchor="e"), L["tip_gather_count"])
        draw_line_bar(PAD, y + 28, W - 2 * PAD, 6, min(count / cap, 1.0), color)
        if full:
            left = int(reset - time.time())
            sub = L["gather_blocked"].format(t=reset_at, d=f"{left // 3600} h {left % 3600 // 60:02d}")
        elif near:
            sub = L["gather_near"].format(n=cap - count)
        else:
            sub = L["gather_left"].format(n=kfmt(cap - count), t=reset_at)
            rate = tr.gather_rate()
            if rate and time.time() + (cap - count) / rate * 3600 < reset:
                sub += L["gather_eta"].format(t=time.strftime("%H:%M", time.localtime(time.time() + (cap - count) / rate * 3600)))
        if entry["failed"]:
            sub += plural(entry["failed"], "gather_failed")
        sub_id = cv.create_text(PAD, y + 42, text=sub, fill=ROSE if near and not full else MIST, font=f_cap, anchor="nw", width=W - 2 * PAD)
        tipped(cv, tips, sub_id, L["tip_gather_sub"])
        y = cv.bbox(sub_id)[3] + 6

        # Ressources du jour sur ce serveur, de la plus récoltée à la moins : les 5 premières, puis « + n autres ».
        items = sorted(entry["items"].items(), key=lambda kv: (tr.item_rank(kv[0]) != 4, -kv[1]))  # les éclatantes d'abord
        if items and tr.show_list:
            cv.create_line(PAD, y, W - PAD, y, fill=RIM)
            cv.create_text(PAD, y + 12, text=L["gather_items"], fill=MIST, font=f_cap, anchor="w")
            y += 22
            for code, qty in items[:5]:
                cy = y + 11
                name = tr.item_name(code) or L["item_unknown"].format(id=int.from_bytes(bytes.fromhex(code), "little"))
                cv.create_text(PAD, cy, text=fit(name, f_cap_font, 200), fill=RANK_COLORS.get(tr.item_rank(code), PEARL), font=f_cap, anchor="w")
                cv.create_text(W - PAD, cy, text=f"×{kfmt(qty)}", fill=GOLD, font=f_num, anchor="e")
                y += 22
            if len(items) > 5:
                cv.create_text(PAD, y + 9, text=plural(len(items) - 5, "gather_more"), fill=MIST, font=f_cap, anchor="w")
                y += 20
            y += 4

        # Par serveur (ou par perso tant que le serveur n'est pas lu), dès qu'il y en a plusieurs aujourd'hui.
        by = tr.gather_today()
        if len(by) > 1 and tr.show_list:
            cv.create_line(PAD, y, W - PAD, y, fill=RIM)
            per_server = not any(k.startswith("@") for k in by)
            cv.create_text(PAD, y + 12, text=L["gather_servers"] if per_server else L["gather_chars"], fill=MIST, font=f_cap, anchor="w")
            y += 22
            for key, e in sorted(by.items(), key=lambda kv: -kv[1]["count"]):
                cy = y + 11
                # le jeu donne un n° de serveur, pas son nom : on l'appelle par ses persos
                who = ", ".join(e["chars"]) if e["chars"] else key.lstrip("@#")
                cv.create_text(PAD, cy, text=fit(who, f_cap_font, 200), fill=PEARL, font=f_cap, anchor="w")
                cv.create_text(W - PAD, cy, text=f"{kfmt(int(e['count']))} / {kfmt(cap)}",
                               fill=(ROSE if e["count"] >= cap * GATHER_NEAR else GOLD) if key == tr.gather_key() else MIST, font=f_num, anchor="e")
                y += 22
            y += 4

        # L'autre vue en une ligne : le dernier familier.
        if hero is not None:
            lvl, pts, need, extra = tr.view(hero)
            y = draw_side_line(y, fit(f"{L['pet_line']} · {tr.name(hero)}", f_cap_font, 210),
                               L["maxed_short"] if need is None else f"{pts} / {need}", None, DONE if need is None else AETHER)
        draw_footer(y, alert=near)

    def kfmt(n):
        return f"{n:,}".replace(",", "\u202f")

    def draw_kina(y):
        """Kinah de monstres du jour du perso en jeu, sur le plafond quotidien."""
        earned, cap = tr.kina_earned(), tr.kina_cap
        full = earned >= cap
        cv.create_line(PAD, y + 4, W - PAD, y + 4, fill=RIM)
        cy_k = y + 18
        cap_txt = f"{cap / 1e6:g}\u202fM" if cap % 100_000 == 0 else kfmt(cap)
        tipped(cv, tips, cv.create_text(PAD, cy_k, text=L["kina"], fill=PEARL, font=f_row_name, anchor="w"), L["tip_kina"])
        cv.create_text(W - PAD, cy_k, text=f"{kfmt(earned)} / {cap_txt}", fill=DONE if full else GOLD, font=f_num, anchor="e")
        draw_kina_bar(PAD, cy_k + 11, W - 2 * PAD, 4, min(earned / cap, 1.0) if cap else 0, full)
        sub = L["kina_full"] if full else L["kina_left"].format(n=kfmt(cap - earned))
        rate = None if full else tr.kina_rate()
        if rate and time.time() + (cap - earned) / rate * 3600 < next_reset():  # comme la récolte : l'heure du plafond
            sub += L["gather_eta"].format(t=time.strftime("%H:%M", time.localtime(time.time() + (cap - earned) / rate * 3600)))
        if not earned:  # depuis le 18/11/2026, les monstres donnent des Kinah liés, que le Pet Meter ne lit pas encore :
            sub = L["kina_wait"]  # rien vu tomber aujourd'hui = compteur en attente, pas une panne
        if tr.char:
            sub = f"{tr.char} · {sub}"
        cv.create_text(PAD, cy_k + 25, text=fit(sub, f_cap_font, W - 2 * PAD), fill=DONE if full else MIST, font=f_cap, anchor="w")
        return cy_k + 33

    def draw_kina_bar(x, y, w, h, p, full):
        def paint(d):
            d.rounded_rectangle((0, 0, w * SS, h * SS), radius=h * SS / 2, fill=rgba(RIM))
            if p > 0:
                d.rounded_rectangle((0, 0, max(w * p, h) * SS, h * SS), radius=h * SS / 2,
                                    fill=rgba(DONE if full else GOLD))
        img = smooth(("kbar", w, h, round(p, 3), full, RIM, GOLD, DONE), w, h, paint)
        cv.create_image(x, y, image=img, anchor="nw")

    farm_shown = {"m": None}  # minutes de session affichées : autosave redessine quand l'horloge de la ligne avance

    def draw_farm(y):
        """Rendement de la session (option ⋯ → Affichage, coupée par défaut) : une ligne, « Session 1 h 12 » puis, par heure
        depuis le lancement ou la dernière remise à zéro, ce qui a bougé (monstres, âmes, Kinah de monstres, récoltes ; les
        récoltes d'abord sur la vue Récolte), autant qu'il en tient dans la largeur ; les totaux au survol."""
        f = tr.farm
        spent = max(time.time() - f["t0"], 1.0)
        minutes = int(spent // 60)
        farm_shown["m"] = minutes
        clock = (L["farm_clock_h"].format(h=minutes // 60, m=minutes % 60) if minutes >= 60
                 else L["farm_clock_m"].format(m=minutes))
        title = L["farm_title"].format(t=clock)
        cv.create_line(PAD, y + 4, W - PAD, y + 4, fill=RIM)
        cy = y + 18
        label = cv.create_text(PAD, cy, text=title, fill=PEARL, font=f_cap, anchor="w")
        tipped(cv, tips, label, L["tip_farm"].format(since=time.strftime("%H:%M", time.localtime(f["t0"])), kills=kfmt(f["kills"]),
                                                     souls=kfmt(f["souls"]), kinah=kfmt(f["kinah"]), gathers=kfmt(f["gathers"])))
        room = W - 2 * PAD - f_cap_font.measure(title) - 12
        if spent < FARM_MIN_SECONDS:
            text = L["farm_soon"]
        else:
            text = ""
            order = ("gathers", "kills", "souls", "kinah") if view_now() == "gather" else ("kills", "souls", "kinah", "gathers")
            for key in order:
                if not f[key]:
                    continue
                per_hour = f[key] * 3600 / spent
                part = L["farm_" + key].format(n=short(per_hour) if key == "kinah" else kfmt(round(per_hour)))
                joined = f"{text} · {part}" if text else part
                if text and f_cap_font.measure(joined) > room:
                    break
                text = joined
            text = text or L["farm_none"]
        cv.create_text(W - PAD, cy, text=fit(text, f_cap_font, max(room, 40)), fill=GOLD, font=f_cap, anchor="e")
        return cy + 12

    def draw_compact_hero(hero, layout):
        """Affichages « Barre » et « Minimal » : renvoie le bas du bloc."""
        if hero is None:
            title = L["empty"] if tr.synced else L["no_data"]
            cv.create_text(PAD, PAD + 10, text=title, fill=PEARL, font=f_row_name, anchor="w")
            if layout == "bar":
                cv.create_text(PAD, PAD + 28, text=L["empty_hint"] if tr.synced else L["no_data_hint"],
                               fill=MIST, font=f_cap, anchor="w", width=W - 2 * PAD)
                return PAD + 44
            return PAD + 22
        lvl, pts, need, extra = tr.view(hero)
        p = anim["p"] if anim["mid"] == hero and anim["p"] is not None else progress(hero)
        maxed = need is None
        bottom = PAD + (60 if layout == "bar" else 22)
        if maxed:
            cv.create_rectangle(1, 1, W - 2, bottom, fill=mix(ABYSS, DONE, 0.18), outline="")
        if maxed:
            badge_txt = L["maxed_short"] + (f" +{extra}" if extra else "")
        else:
            badge_txt = f"{pts} / {need}"
        # valeur à droite (pastille verte si au max)
        rid = cv.create_text(W - PAD, PAD + 10, text=badge_txt, fill=ABYSS if maxed else AETHER, font=f_num, anchor="e")
        if maxed:
            x0, y0, x1, y1 = cv.bbox(rid)
            pill = cv.create_rectangle(x0 - 7, y0 - 2, x1 + 7, y1 + 2, fill=DONE, outline="")
            cv.tag_lower(pill, rid)
            tipped(cv, tips, [rid, pill], L["tip_maxed"], underline=False)
            right = x0 - 14
        else:
            tipped(cv, tips, rid, L["tip_points"])
            right = cv.bbox(rid)[0] - 10
        if layout == "mini":
            if not maxed:
                tipped(cv, tips, draw_pips(right - 36, PAD + 10, lvl, pts), L["tip_pips"], underline=False)
                right -= 44
            cv.create_text(PAD, PAD + 10, text=fit(tr.name(hero), f_row_name, right - PAD),
                           fill=PEARL, font=f_row_name, anchor="w")
        else:
            cv.create_text(PAD, PAD + 10, text=fit(tr.name(hero), f_hero_name, right - PAD),
                           fill=PEARL, font=f_hero_name, anchor="w")
            tipped(cv, tips, draw_bar(PAD, PAD + 26, W - 2 * PAD, 8, p, maxed), L["tip_bar"], underline=False)
            sub = (next_pet(hero) or L["maxed_banner"]) if maxed else L["left_to"].format(n=need - pts, to=L["to"][lvl])
            if not maxed and pace_text(hero, need - pts):
                sub += " · " + pace_text(hero, need - pts)
            cv.create_text(PAD, PAD + 48, text=fit(sub, f_cap_font, W - 2 * PAD), fill=DONE if maxed else MIST, font=f_cap, anchor="w")
        hits.append((0, bottom, hero))
        return bottom

    def tick_anim():
        if anim["p"] is None:
            return
        # Overlay caché (masquage auto, petit message, icône) : pas d'animation, l'état final directement. Sinon 30 images/s :
        # chaque image redessine tout l'overlay, et en farmant les âmes arrivent toutes les secondes.
        if not visible["v"] or hide["hidden"]:
            anim["p"] = None
            draw()
            return
        k = min((time.time() - anim["t0"]) / ANIM_SEC, 1.0)
        ease = 1 - (1 - k) ** 3
        anim["p"] = anim["from"] + (anim["to"] - anim["from"]) * ease
        if k >= 1.0:
            anim["p"] = None
        draw()
        if anim["p"] is not None:
            root.after(33, tick_anim)

    dirty = {"v": False}
    sync_state = {"v": ("idle", None)}
    update_state = {"v": None}  # version téléchargée, prête à installer
    info_state = {"v": None}    # (clé de texte, fin d'affichage) : message temporaire en bas
    if notmeter_imported:  # un message de quelques secondes : les réglages de combat viennent de NotMeter
        info_state["v"] = ("combat_imported", time.time() + 12)
        root.after(12200, lambda: draw())

    toast = {"win": None, "canvas": None, "job": None}
    pet_run = {"last": 0.0, "kills": 0, "pets": set(), "souls": 0}  # série d'âmes en cours (message des familiers)

    def show_toast(w, h, paint, ms):
        """Le petit message en bas à droite de la fenêtre du jeu (de l'écran à défaut), partagé par la récolte et les
        familiers : paint(canvas) le dessine ; il s'efface seul au bout de ms (ou au clic) et l'overlay ne bouge pas."""
        if toast["win"] is None or not toast["win"].winfo_exists():
            win = toast["win"] = tk.Toplevel(root)
            win.withdraw()  # placé avant d'être montré (sinon il apparaît un instant en haut à gauche)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.94)
            c = toast["canvas"] = tk.Canvas(win, highlightthickness=0, bd=0)
            c.pack(fill="both", expand=True)
            c.bind("<Button-1>", lambda e: win.withdraw())
        win, c = toast["win"], toast["canvas"]
        c.delete("all")
        c.configure(width=w, height=h, bg=ABYSS)
        c.create_rectangle(0, 0, w - 1, h - 1, outline=RIM)
        paint(c)
        try:
            game = find_game_window()
        except Exception:
            game = None
        right, bottom = (game[2], game[3]) if game else (root.winfo_screenwidth(), root.winfo_screenheight() - 40)
        win.geometry(f"{w}x{h}+{right - w - 18}+{bottom - h - 18}")
        win.deiconify()
        win.lift()
        if toast["job"]:
            root.after_cancel(toast["job"])
        toast["job"] = root.after(ms, win.withdraw)

    def pet_toast(mid, amount, before):
        """Familiers en mode discret (menu Affichage) : un seul petit message, mis à jour à chaque âme, même en farmant
        vite : le familier et ses âmes, son niveau (ou « niveau atteint », en or), et la série en cours (monstres, familiers
        et âmes depuis le début ; une pause de plus de PET_RUN_GAP s en commence une autre). Il reste 4 s après la dernière
        âme, avec une barre en bas : le niveau en cours du familier."""
        now = time.time()
        if now - pet_run["last"] > PET_RUN_GAP:
            pet_run.update(kills=0, pets=set(), souls=0)
        pet_run.update(last=now, kills=pet_run["kills"] + 1, souls=pet_run["souls"] + amount)
        pet_run["pets"].add(mid)
        lvl, pts, need, _ = tr.view(mid)
        up = lvl > before
        if need is None:
            sub = L["toast_pet_up"].format(n=lvl) if up else L["maxed_banner"]
        else:
            sub = (L["toast_pet_up"].format(n=lvl) if up else L["lvl_short"].format(n=lvl)) + f" · {pts} / {need}"
            if amount > 0:  # au même nombre d'âmes par monstre : combien il en reste pour le niveau suivant
                sub += " · " + L["toast_pet_left"].format(n=-(-(need - pts) // amount))
        run = (L["toast_pet_run"].format(k=kfmt(pet_run["kills"]), pets=plural(len(pet_run["pets"]), "toast_pet_pets"),
                                         q=kfmt(pet_run["souls"])) if pet_run["kills"] > 1 else None)
        full = L["toast_pet_gain"].format(name=tr.name(mid), q=kfmt(amount))
        w = min(max(250, f_mid_font.measure(full) + 28, f_cap_font.measure(run or "") + 28), 380)
        rest = L["toast_pet_gain"].format(name="", q=kfmt(amount))
        line = L["toast_pet_gain"].format(name=fit(tr.name(mid), f_mid_font, w - 28 - f_mid_font.measure(rest)), q=kfmt(amount))
        h = 58 if run else 44
        frac = 1.0 if need is None else pts / need

        def paint(c):
            c.create_rectangle(0, 0, 3, h, fill=GOLD if up else AETHER, outline="")
            c.create_text(14, 15, text=line, fill=PEARL, font=f_mid, anchor="w")
            c.create_text(14, 32, text=fit(sub, f_cap_font, w - 28), fill=GOLD if up else DONE if need is None else MIST,
                          font=f_cap, anchor="w")
            if run:
                c.create_text(14, 46, text=fit(run, f_cap_font, w - 28), fill=MIST, font=f_cap, anchor="w")
            c.create_rectangle(3, h - 3, 3 + int((w - 4) * frac), h - 1, fill=DONE if need is None else AETHER, outline="")
        show_toast(w, h, paint, 4000)

    def gather_toast(failed, qty, better=False, item=None):
        """Récolte en mode discret (menu Affichage) : un petit message en bas à droite de la fenêtre du jeu (de l'écran à
        défaut) : la ressource et sa quantité (ou « ratée »), puis « rang supérieur » et le compteur du jour ; il s'efface
        seul au bout de 3 s (ou au clic) et l'overlay ne bouge pas. Il s'élargit au nom de la ressource (jusqu'à 380 px)."""
        n = tr.gather_entry()["count"]
        name = None if failed or item is None else tr.item_name(item)
        if failed:
            line = L["toast_gather_fail"]
        elif name:  # « ✓ Minerai d'orichalque ×3 »
            line = L["toast_gather_item"].format(item=name, q=kfmt(qty))
        else:
            line = L["toast_gather_better" if better else "toast_gather_ok"].format(q=kfmt(qty))
        sub = ((L["toast_gather_up"] if better and name else "") +
               (L["toast_gather_count"].format(n=kfmt(n), cap=kfmt(GATHER_CAP)) if n else "")).strip(" ·")
        # Comme la vue Récolte (cachée en mode discret) : au rythme actuel, l'heure du plafond, si c'est avant la remise à zéro.
        rate = tr.gather_rate()
        if n and n < GATHER_CAP and rate and time.time() + (GATHER_CAP - n) / rate * 3600 < next_reset():
            sub += L["toast_gather_eta"].format(t=time.strftime("%H:%M", time.localtime(time.time() + (GATHER_CAP - n) / rate * 3600)))
        w, h = min(max(250, f_mid_font.measure(line) + 28, f_cap_font.measure(sub) + 28), 380), 44 if sub else 30
        if f_mid_font.measure(line) + 28 > w:  # nom trop long : raccourci, la quantité reste visible
            rest = L["toast_gather_item"].format(item="", q=kfmt(qty))
            line = L["toast_gather_item"].format(item=fit(name, f_mid_font, w - 28 - f_mid_font.measure(rest)), q=kfmt(qty))

        rank = tr.item_rank(item) if not failed and item is not None else 1

        def paint(c):
            c.create_rectangle(0, 0, 3, h, fill=ROSE if failed else RANK_COLORS.get(rank, DONE), outline="")
            # Couleur du nom en jeu : vert (grande pureté / fraîche), bleu (pur), or (éclatante, ton « Gold »).
            c.create_text(14, 15, text=line, fill=ROSE if failed else RANK_COLORS.get(rank, PEARL), font=f_mid, anchor="w")
            if sub:
                c.create_text(14, 32, text=fit(sub, f_cap_font, w - 28), fill=GOLD if n >= GATHER_NEAR * GATHER_CAP or (better and name) else MIST, font=f_cap, anchor="w")
        show_toast(w, h, paint, 3000)

    # Relevé HdV (⋯ → Outils) : une petite pastille au-dessus du jeu ; la touche (F9) capture la fenêtre du jeu (pastille
    # cachée le temps de la capture), chaque capture est lue aussitôt par Aion 2 Builder sans fenêtre et la pastille dit ce
    # qui est lu ; « Envoyer » note tout d'un coup, puis la pastille s'en va. Rien ne tourne en dehors d'un relevé.
    hdv = {"session": None, "hotkey": None, "win": None, "canvas": None, "gen": 0}
    hdv_drag = {}

    def hdv_reset():
        hdv.update(lines={}, seen=set(), shots=0, reading=0, status=None, tone="mist", label=None,
                   sending=False, send_after=False, confirm=False, done=False, misses=0, excluded=False)

    hdv_reset()

    def hdv_start():
        hdv_close()
        exe, label = builder_exe()
        if not exe:
            info_state["v"] = ("hdv_no_builder", time.time() + 10)
            root.after(10200, draw)
            draw()
            return
        hdv_reset()
        hdv["gen"] += 1
        hdv["label"] = label
        session = HdvSession(exe, events.put)
        if not hdv_hotkey(session):
            session.close()
            return
        hdv["session"] = session
        hdv_say(L["hdv_hint_auto"] if tr.hdv_auto else L["hdv_hint"].format(k=tr.hdv_key))
        gen = hdv["gen"]
        root.after(1500, lambda: hdv_tick(gen))

    def hdv_tick(gen):
        """Relevé automatique : toutes les 2 s (5 s tant que le Marché n'est pas vu), une capture si le jeu est au premier
        plan, qu'aucune lecture n'est en cours et que l'écran a changé. Marché refermé après des prix lus : envoi tout seul."""
        session = hdv["session"]
        if session is None or hdv["gen"] != gen or hdv["sending"] or hdv["done"]:
            return
        if tr.hdv_auto and hdv["reading"] <= 0:
            try:
                if game_in_front():
                    win = hdv["win"]
                    if not hdv["excluded"] and win is not None and win.winfo_exists():
                        win.withdraw()  # Windows trop ancien pour cacher la pastille des captures : elle s'efface un instant
                        root.update_idletasks()
                    try:
                        session.shoot(auto=True)
                    finally:
                        if not hdv["excluded"] and win is not None and win.winfo_exists():
                            win.deiconify()
            except Exception as e:
                log_rare("hdv-auto", "relevé HdV automatique :", repr(e))
        root.after(2000 if hdv["misses"] == 0 else 5000, lambda: hdv_tick(gen))

    def hdv_hotkey(session):
        """Regarde la touche du relevé, quelle que soit la fenêtre active (le jeu d'habitude)."""
        hk = HdvHotkey(HDV_KEYS.get(tr.hdv_key, HDV_KEYS["F9"]), lambda: events.put(("hdv", "key", session)))
        hdv["hotkey"] = hk
        return hk.start()

    def hdv_close():
        if hdv["hotkey"]:
            hdv["hotkey"].stop()
        if hdv["session"]:
            hdv["session"].close()
        hdv["hotkey"] = hdv["session"] = None
        hdv["done"] = False
        if hdv["win"] is not None and hdv["win"].winfo_exists():
            tr.hdv_pos = [hdv["win"].winfo_x(), hdv["win"].winfo_y()]
            dirty["v"] = True
            hdv["win"].destroy()
        hdv["win"] = None

    def hdv_set_key(k):
        tr.hdv_key = k
        dirty["v"] = True
        if hdv["session"] and hdv["hotkey"]:  # relevé en cours : la nouvelle touche remplace l'ancienne
            hdv["hotkey"].stop()
            hdv["hotkey"] = None
            if hdv_hotkey(hdv["session"]):
                hdv_say(L["hdv_hint"].format(k=k))
            else:
                hdv_close()

    def hdv_say(text, tone="mist"):
        hdv["status"], hdv["tone"], hdv["confirm"] = text, tone, False
        hdv_draw()

    def hdv_draw():
        if hdv["session"] is None and not hdv["done"]:
            return
        w, h = 320, 66
        if hdv["win"] is None or not hdv["win"].winfo_exists():
            win = hdv["win"] = tk.Toplevel(root)
            win.withdraw()  # placée avant d'être montrée
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.95)
            c = hdv["canvas"] = tk.Canvas(win, width=w, height=h, highlightthickness=0, bd=0)
            c.pack(fill="both", expand=True)
            c.bind("<ButtonPress-1>", hdv_press)
            c.bind("<B1-Motion>", hdv_move)
            pos = tr.hdv_pos
            if not pos:  # en haut, au milieu de la fenêtre du jeu (de l'écran à défaut) ; elle se déplace à la souris
                try:
                    game = find_game_window()
                except Exception:
                    game = None
                pos = [(game[0] + game[2]) // 2 - w // 2, game[1] + 48] if game else [root.winfo_screenwidth() // 2 - w // 2, 48]
            win.geometry(f"{w}x{h}+{pos[0]}+{pos[1]}")
            win.deiconify()
            win.update_idletasks()
            hdv["excluded"] = hide_from_capture(win)
        c = hdv["canvas"]
        c.delete("all")
        c.configure(bg=ABYSS)
        c.create_rectangle(0, 0, w - 1, h - 1, outline=RIM)
        c.create_rectangle(0, 0, 3, h, fill=AETHER, outline="")
        c.create_text(12, 13, text=L["hdv_title"].format(k=tr.hdv_key), fill=PEARL, font=f_cap, anchor="w")
        count = plural(hdv["shots"], "hdv_shots") + " · " + plural(len(hdv["lines"]), "hdv_prices")
        c.create_text(w - 10, 13, text=count, fill=MIST, font=f_cap, anchor="e")
        tone = {"ok": DONE, "warn": GOLD, "bad": ROSE}.get(hdv["tone"], MIST)
        c.create_text(12, 33, text=fit(hdv["status"] or "", f_cap_font, w - 24), fill=tone, font=f_cap, anchor="w")
        market = L["hdv_market"].format(m=hdv["label"]) if hdv["label"] else L["hdv_market_none"]
        c.create_text(12, 53, text=fit(market, f_cap_font, w - 140), fill=MIST, font=f_cap, anchor="w")
        if not hdv["done"] and not hdv["sending"]:
            x1 = w - 32
            x0 = x1 - f_cap_font.measure(L["hdv_send"]) - 20
            c.create_rectangle(x0, 44, x1, 62, fill=AETHER, outline="", tags=("send",))
            c.create_text((x0 + x1) // 2, 53, text=L["hdv_send"], fill=ABYSS, font=f_cap, tags=("send",))
        c.create_text(w - 15, 53, text="✕", fill=MIST, font=f_cap, tags=("cancel",))
        hdv["win"].lift()

    def hdv_press(e):
        tags = hdv["canvas"].gettags("current")
        hdv_drag.clear()
        if "send" in tags:
            return hdv_send()
        if "cancel" in tags:
            return hdv_cancel()
        hdv_drag["x"], hdv_drag["y"] = e.x_root - hdv["win"].winfo_x(), e.y_root - hdv["win"].winfo_y()

    def hdv_move(e):
        if "x" in hdv_drag and hdv["win"] is not None:
            hdv["win"].geometry(f"+{e.x_root - hdv_drag['x']}+{e.y_root - hdv_drag['y']}")

    def hdv_shoot(session):
        """La touche : la pastille se cache le temps de la capture (elle ne doit pas masquer le Marché), puis revient."""
        win = hdv["win"]
        if win is not None and win.winfo_exists():
            win.withdraw()

        def grab():
            try:
                if hdv["session"] is session:
                    session.shoot()
            except Exception as e:
                log("relevé HdV, capture :", repr(e))
                hdv_say(L["hdv_error"].format(n=session.n + 1), "bad")
            finally:
                if win is not None and win.winfo_exists():
                    win.deiconify()
                    win.lift()
        root.after(80, grab)

    def hdv_send():
        if hdv["sending"] or hdv["session"] is None:
            return
        if hdv["hotkey"]:  # plus de captures : la touche revient au jeu
            hdv["hotkey"].stop()
            hdv["hotkey"] = None
        hdv["sending"] = True
        if hdv["reading"] > 0:  # une capture est encore en lecture : l'envoi part juste après
            hdv["send_after"] = True
            return hdv_say(L["hdv_wait"])
        hdv_go()

    def hdv_go():
        if not hdv["lines"]:
            hdv_say(L["hdv_nothing"])
            return hdv_finish(2500)
        hdv_say(L["hdv_sending"])
        hdv["session"].send(list(hdv["lines"].values()))

    def hdv_finish(ms):
        hdv["done"] = True
        if hdv["session"]:
            hdv["session"].close()
        hdv["session"] = None
        hdv_draw()
        gen = hdv["gen"]
        root.after(ms, lambda: hdv["gen"] == gen and hdv["session"] is None and hdv_close())

    def hdv_cancel():
        if hdv["sending"] and not hdv["done"]:
            return  # l'envoi est parti : il va au bout (sinon des lignes seraient perdues)
        if hdv["lines"] and not hdv["confirm"] and not hdv["done"]:
            hdv_say(L["hdv_confirm"].format(p=plural(len(hdv["lines"]), "hdv_prices")), "warn")
            hdv["confirm"] = True
            return
        hdv_close()

    def hdv_event(ev):
        session = hdv["session"]
        if session is None or ev[2] is not session:
            return  # relevé fermé entre-temps
        kind = ev[1]
        if kind == "key":
            return hdv_shoot(session)
        if kind == "nogame":
            return hdv_say(L["hdv_nogame"], "warn")
        if kind == "busy":
            hdv["shots"] += 1
            hdv["reading"] += 1
            return hdv_say(L["hdv_reading"].format(n=ev[3]))
        if kind == "read":
            hdv["reading"] -= 1
            n, read = ev[3], ev[4] or {}
            lines = [x for x in read.get("lines") or [] if x.get("name") and x.get("price")]
            if tr.hdv_auto and not lines and read.get("problem") != "error":
                # Automatique : pas de Marché sur cette capture. Après des prix lus, ~30 s sans Marché : envoi ; rien en 10 min : fin.
                hdv["misses"] += 1
                if hdv["lines"] and hdv["misses"] >= 6:
                    hdv_say(L["hdv_autosend"])
                    hdv_send()
                elif not hdv["lines"] and hdv["misses"] >= 120:
                    hdv_say(L["hdv_idle"], "warn")
                    hdv_finish(6000)
                elif not hdv["lines"]:
                    hdv_say(L["hdv_waiting"])
                if hdv["send_after"] and hdv["reading"] <= 0:
                    hdv["send_after"] = False
                    hdv_go()
                return
            if lines:
                hdv["misses"] = 0
            if read.get("problem") == "error":
                hdv_say(L["hdv_error"].format(n=n), "bad")
            elif read.get("problem"):
                hdv_say(L["hdv_titles"].format(n=n), "warn")
            elif not lines:
                # Un Builder d'avant la v1.1.121 ne lit pas les pièces d'équipement du Marché (et ne renvoie pas « reader »).
                hdv_say(L["hdv_old" if (read.get("reader") or 1) < 2 else "hdv_empty"].format(n=n), "warn")
            else:
                sig = tuple(sorted((x["name"].lower(), x["price"], bool(x.get("world"))) for x in lines))
                if sig in hdv["seen"]:
                    if not tr.hdv_auto:  # automatique : une page déjà lue revient souvent (retour en arrière), sans gêne
                        hdv_say(L["hdv_dup"].format(n=n), "warn")
                else:
                    hdv["seen"].add(sig)
                    for x in lines:  # un objet vu sur deux pages : la dernière lecture l'emporte (marché mondial à part)
                        hdv["lines"][(" ".join(x["name"].lower().split()), bool(x.get("world")))] = x
                    names = ", ".join(x["name"] for x in lines[:2]) + ("…" if len(lines) > 2 else "")
                    hdv_say(L["hdv_read"].format(names=names, p=plural(len(lines), "hdv_prices")), "ok")
            if hdv["send_after"] and hdv["reading"] <= 0:
                hdv["send_after"] = False
                hdv_go()
            return
        if kind == "sent":
            sent = ev[3] or {}
            done, pending, error = sent.get("done", 0), sent.get("pending", 0), sent.get("error")
            for r in sent.get("refused") or []:
                log("relevé HdV, refusé :", r)
            if error and not done:
                hdv_say(L["hdv_failed"].format(e=error), "bad")
            else:
                text = L["hdv_sent"].format(m=sent.get("market") or "?", p=plural(done, "hdv_prices"))
                hdv_say(text + (L["hdv_sent_pending"].format(n=pending) if pending else ""), "ok")
            hdv_finish(9000)

    def pump():
        changed = False
        while True:
            try:
                ev = events.get_nowait()
            except queue.Empty:
                break
            if ev[0] == "conn":
                if online["v"] != ev[1]:
                    online["v"] = ev[1]; changed = True
                continue
            if ev[0] == "problem":
                problem["v"] = ev[1]; changed = True
                continue
            if ev[0] == "game_changed":  # ("game_changed", comptes) : le jeu a changé ; ("game_changed", None) : c'est revenu
                if ev[1] is None:
                    if problem["v"] and problem["v"][0] == "changed_title":
                        problem["v"] = None; changed = True
                    continue
                problem["v"] = ("changed_title", "changed_hint", RELEASES_PAGE); changed = True
                log("le jeu a changé :", json.dumps(ev[1]))
                key = (tr.sync_key or "").strip()
                if tr.auto_report and key and tr.changed_reported != VERSION:
                    tr.changed_reported = VERSION; dirty["v"] = True
                    report = bug_report(tr, "Alerte automatique : le jeu a changé ses messages. Comptes sur la fenêtre (aucun contenu) : "
                                        + json.dumps(ev[1]))
                    threading.Thread(target=lambda: send_bug(report, key), daemon=True).start()
                continue
            if ev[0] == "sync":
                sync_state["v"] = ev[1]; changed = True
                continue
            if ev[0] == "settings":  # réglages plus récents de ton autre PC (Aion 2 Todo) : repris tout de suite
                if iso_time(ev[1]) > iso_time(tr.settings_changed or SETTINGS_EPOCH):
                    theme, lang = tr.theme, tr.ui_lang
                    tr.apply_settings(ev[2], ev[1])
                    FIGHTS.enabled, FIGHTS.all_kinds = tr.record_fights, tr.record_all_fights
                    if tr.theme != theme:
                        set_theme(tr.theme or "abysse")
                    if tr.ui_lang != lang:
                        set_lang(tr.ui_lang)
                    info_state["v"] = ("settings_synced", time.time() + 6)
                    root.after(6200, draw)
                    dirty["v"] = changed = True
                continue
            if ev[0] == "bug":  # signalement envoyé (ou gardé sur ce PC) : réponse dans sa fenêtre
                bug_done(ev[1])
                continue
            if ev[0] == "update":
                if ev[1][0] == "ready":
                    # Mises à jour automatiques : pas de pastille, un message de quelques secondes quand une version
                    # arrive (ou après « Vérifier ») ; elle s'installe en quittant.
                    asked = info_state["v"] is not None and info_state["v"][0] == "update_dl"
                    if tr.auto_update and (asked or update_state["v"] != ev[1][1]):
                        info_state["v"] = ("update_auto", time.time() + 8, {"nv": ev[1][1]})
                        root.after(8200, draw)
                    update_state["v"] = ev[1][1]
                else:  # message temporaire : à jour / téléchargement / échec
                    info_state["v"] = (ev[1][1], time.time() + 6)
                    root.after(6200, draw)
                changed = True
                continue
            if ev[0] == "fight":  # combat écrit pour Aion 2 Builder : un message de quelques secondes
                best = ev[3] if len(ev) > 3 else None  # ton record sur ce boss avant ce combat
                key = "fight_saved" if not best else "fight_record" if ev[2] > best else "fight_vs_best"
                info_state["v"] = (key, time.time() + 8, {"d": ev[1], "dps": f"{ev[2]:,}".replace(",", " "),
                                                          "best": f"{best or 0:,}".replace(",", " ")})
                root.after(8200, draw)
                changed = True
                continue
            if ev[0] == "hdv":  # relevé HdV : touche, captures lues, envoi
                hdv_event(ev)
                continue
            if ev[0] == "tray":  # команды из значка в трее (приходят из его потока)
                toggle_visible() if ev[1] == "toggle" else quit_()
                continue
            if (ev[0] == "gather" or (ev[0] == "gather_count" and ev[2])) and not tr.gather_toast:
                hide["last"] = time.time()  # récolte : l'overlay revient (masquage auto), sur la vue Récolte
                set_hidden(False)
            if ev[0] == "gain":
                mid = ev[1]
                if not tr.pet_toast:
                    hide["last"] = time.time()  # butin de familier : l'overlay revient (masquage auto)
                    set_hidden(False)
                before = tr.view(mid)[0]
                start = anim["p"] if anim["mid"] == mid and anim["p"] is not None else progress(mid)
                tr.on_event(ev)
                anim.update(mid=mid, p=start, to=progress(mid), t0=time.time())
                anim["from"] = start
                root.after(33, tick_anim)
                if tr.pet_toast:  # mode discret : le message cumulé en bas à droite
                    pet_toast(mid, ev[2], before)
            else:
                tr.on_event(ev)
            if ev[0] == "gather" and tr.gather_toast:  # mode discret : le message en bas à droite, compteur à jour
                gather_toast(ev[3], ev[2], len(ev) > 4 and ev[4], ev[1])
            if ev[0] in ("gather", "gather_count", "kina", "char", "boss_kill"):  # récoltes, Kinah, boss : tâches d'Aion 2 Todo
                syncer.kick_daily()
            if ev[0] == "kina" and not tr.show_kina:  # (le perso, lui, peut changer le compteur de récolte affiché)
                dirty["v"] = True
                continue
            if ev[0] in ("state", "gain", "crystal"):
                syncer.kick()
            changed = True; dirty["v"] = True
        if changed:
            draw()
        root.after(100, pump)

    saved_at = {"t": 0.0}

    def autosave():
        # Toutes les 3 s : l'overlay reste au-dessus du jeu ; l'état n'est écrit sur le disque qu'au plus toutes les 10 s pendant
        # le farm (chaque âme le modifie), et toujours en quittant.
        if dirty["v"] and time.time() - saved_at["t"] >= 10:
            dirty["v"] = False
            saved_at["t"] = time.time()
            tr.save()
        SOULS.tick(time.time())  # âmes par carte : hors combat, au plus toutes les 10 s
        if LIVE.history_version != hist_saved["v"]:  # un combat fini s'est ajouté à l'historique
            hist_saved["v"] = LIVE.history_version
            with LIVE.lock:
                kept = list(LIVE.history)
            try:
                save_history(kept)
            except Exception as e:
                log("historique :", repr(e))
        if farm_ready["v"]:
            farm_ready["v"] = False
            if visible["v"]:
                draw()  # le suivant conseillé peut maintenant s'afficher
        if tr.farm_rates and visible["v"] and int((time.time() - tr.farm["t0"]) // 60) != farm_shown["m"]:
            draw()  # rendement de la session : l'horloge et les chiffres par heure avancent aussi sans butin
        if visible["v"]:
            root.lift()
            root.attributes("-topmost", True)
            if tips.win is not None:  # une infobulle ouverte reste au-dessus de l'overlay
                tips.win.lift()
        if hdv["win"] is not None and hdv["win"].winfo_exists() and hdv["win"].winfo_viewable():
            hdv["win"].lift()  # la pastille du relevé HdV reste au-dessus du jeu
        root.after(3000, autosave)

    # перетаскивание за любое место
    drag = {}

    def press(e):
        drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()
        drag["moved"] = False

    def move(e):
        drag["moved"] = True
        root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}")

    def release(e):
        if drag.get("moved"):
            tr.pos = [root.winfo_x(), root.winfo_y()]
            dirty["v"] = True
        else:
            tags = {t for i in cv.find_overlapping(e.x - 8, e.y - 8, e.x + 8, e.y + 8) for t in cv.gettags(i)}
            if "link" in tags and problem["v"] and problem["v"][2]:
                webbrowser.open(problem["v"][2])
            elif "menu" in tags:
                main_menu(e)
            elif "copy" in tags and "hist" not in tags:  # ⧉ : le tableau en image dans le presse-papiers
                copy_board()
            elif "hist" in tags:  # ≡ historique, en tête de la vue Combat
                open_history()
            elif "update" in tags:
                apply_update()
            elif tags & {"tab_pets", "tab_gather", "tab_combat"}:  # onglet : vue verrouillée
                tr.view_mode = next(t[4:] for t in ("tab_pets", "tab_gather", "tab_combat") if t in tags)
                dirty["v"] = True
                draw()
            elif "tab_auto" in tags and tr.view_mode != "auto":  # FIXÉE : retour en auto
                tr.view_mode = "auto"
                dirty["v"] = True
                draw()
            else:  # une ligne du tableau de combat (au point près : les lignes se touchent) : le détail du joueur
                at = {t for i in cv.find_overlapping(e.x, e.y, e.x, e.y) for t in cv.gettags(i)}
                row = next((t[5:] for t in at if t.startswith("prow_")), None)
                if row:
                    open_player("me" if row == "me" else int(row))

    cv.tag_bind("update", "<Enter>", lambda e: cv.config(cursor="hand2"))
    cv.tag_bind("update", "<Leave>", lambda e: cv.config(cursor=""))
    cv.tag_bind("tab", "<Enter>", lambda e: cv.config(cursor="hand2"))
    cv.tag_bind("tab", "<Leave>", lambda e: cv.config(cursor=""))
    cv.tag_bind("tipq", "<Enter>", lambda e: cv.config(cursor="question_arrow"))  # survol : une explication
    cv.tag_bind("tipq", "<Leave>", lambda e: cv.config(cursor=""))
    cv.tag_bind("hist", "<Enter>", lambda e: cv.config(cursor="hand2"))
    cv.tag_bind("hist", "<Leave>", lambda e: cv.config(cursor=""))
    cv.tag_bind("copy", "<Enter>", lambda e: cv.config(cursor="hand2"))
    cv.tag_bind("copy", "<Leave>", lambda e: cv.config(cursor=""))
    cv.tag_bind("prow", "<Enter>", lambda e: cv.config(cursor="hand2"))
    cv.tag_bind("prow", "<Leave>", lambda e: cv.config(cursor=""))
    cv.tag_bind("link", "<Enter>", lambda e: cv.config(cursor="hand2"))
    cv.tag_bind("link", "<Leave>", lambda e: cv.config(cursor=""))
    cv.bind("<ButtonPress-1>", press)
    cv.bind("<B1-Motion>", move)
    cv.bind("<ButtonRelease-1>", release)

    def quit_():
        hdv_close()
        RECORDER.stop()
        if visible["v"]:
            tr.pos = [root.winfo_x(), root.winfo_y()]
        tr.save()
        SOULS.tick(time.time(), force=True)
        if tray["icon"]:
            tray["icon"].stop()
        root.destroy()
        if tr.auto_update:  # mise à jour téléchargée : installée maintenant, le prochain lancement sera la nouvelle version
            updater.apply(relaunch=False)

    visible = {"v": True}
    tray = {"icon": None}
    opacity = {"v": 0.94}
    hide = {"hidden": False, "last": time.time()}

    def set_hidden(hidden):
        if hide["hidden"] != hidden:
            hide["hidden"] = hidden
            # Presque invisible plutôt qu'invisible : la fenêtre reçoit encore le survol qui la rappelle.
            root.attributes("-alpha", HIDDEN_ALPHA if hidden else opacity["v"])

    def hide_tick():
        """Masquage auto : sans butin de familier depuis tr.hide_after secondes (souris hors de l'overlay, pas de menu
        ouvert), l'overlay se cache ; le survol ou le prochain butin le rappelle. Un problème affiché (Npcap, lecture)
        le garde visible : sinon on le croirait en marche."""
        now = time.time()
        try:
            px, py = root.winfo_pointerxy()
            x, y = root.winfo_rootx(), root.winfo_rooty()
            over = x <= px < x + root.winfo_width() and y <= py < y + root.winfo_height()
            if over or root.grab_current() is not None or not tr.auto_hide or problem["v"] or LIVE.showing():
                hide["last"] = now
                set_hidden(False)
            elif now - hide["last"] >= tr.hide_after:
                set_hidden(True)
        except tk.TclError:
            pass
        root.after(250, hide_tick)

    def toggle_visible():
        if visible["v"]:
            tr.pos = [root.winfo_x(), root.winfo_y()]
            root.withdraw()
        else:
            root.deiconify()
            root.geometry(f"+{tr.pos[0]}+{tr.pos[1]}" if tr.pos else "")
            root.attributes("-topmost", True)
            hide["last"] = time.time()  # réaffiché : il reste visible le temps du délai
            set_hidden(False)
        visible["v"] = not visible["v"]
        if tray["icon"]:
            tray["icon"].update_menu()

    def start_tray():
        """Значок в трее: окно без рамки не видно ни в панели задач, ни в Alt+Tab."""
        try:
            import pystray
            from PIL import Image, IcoImagePlugin  # noqa: F401 - le format ICO déclaré d'avance : Image.open ne charge plus
            # tous les formats de Pillow (AVIF, WebP… : plusieurs Mo pour rien), ni pystray en enregistrant l'icône
            img = Image.open(os.path.join(RES_DIR, "assets", "icon.ico"))
            menu = pystray.Menu(
                pystray.MenuItem(lambda item: L["hide_overlay"] if visible["v"] else L["show_overlay"],
                                 lambda: events.put(("tray", "toggle")), default=True),
                pystray.MenuItem(lambda item: L["quit"], lambda: events.put(("tray", "quit"))))
            tray["icon"] = pystray.Icon("AION2-pet-meter", img, APP_NAME, menu)
            tray["icon"].run_detached()
        except Exception as e:
            log("tray:", repr(e))

    def menu_at(e, items):
        """Menu contextuel : (libellé, action), (libellé, [sous-menu]) à toute profondeur, None = séparateur."""
        def build(parent, entries):
            m = tk.Menu(parent, tearoff=0, bg=ABYSS, fg=PEARL, activebackground=RIM, activeforeground=PEARL, bd=0, font=(CAP, 9))
            for it in entries:
                if it is None:
                    m.add_separator()
                elif isinstance(it[1], list):
                    m.add_cascade(label=it[0], menu=build(m, it[1]))
                else:
                    m.add_command(label=it[0], command=it[1])
            return m
        build(root, items).tk_popup(e.x_root, e.y_root)
        hide["last"] = time.time()  # menu fermé : pas de masquage immédiat si la souris est restée sur le menu

    def main_menu(e):
        def clear():
            tr.recent.clear(); dirty["v"] = True; draw()
        def set_opacity(a):
            opacity["v"] = a
            if not hide["hidden"]:
                root.attributes("-alpha", a)
        def flip_capture():  # prise au lancement : la capture en cours ne change pas
            tr.capture_game_only = not tr.capture_game_only; dirty["v"] = True
            info_state["v"] = ("capture_restart", time.time() + 6)
            root.after(6200, draw)
            draw()
        def flip_hdv_auto():
            tr.hdv_auto = not tr.hdv_auto; dirty["v"] = True
            if hdv["session"]:
                hdv["misses"] = 0
                hdv_say(L["hdv_hint_auto"] if tr.hdv_auto else L["hdv_hint"].format(k=tr.hdv_key))
            draw()
        def flip_auto_report():
            tr.auto_report = not tr.auto_report; dirty["v"] = True; draw()
        def flip_auto_update():  # décochée : la pastille revient pour une version déjà téléchargée
            tr.auto_update = not tr.auto_update; dirty["v"] = True; draw()
        alpha = [(f"{int(a * 100)}%", lambda a=a: set_opacity(a)) for a in (1.0, 0.94, 0.8, 0.6)]
        # Regroupé (7 entrées au lieu de 20) : l'affichage, le combat, le Kinah, la langue, Aion 2 Todo, les outils,
        # puis mise à jour et sortie. Pendant un enregistrement, ses repères restent en tête, à portée de clic.
        display = [*layout_items(), None, (L["theme"], theme_items()), (L["opacity"], alpha), (L["hide_menu"], hide_items())]
        combat = [*combat_items(), None, (L["hist_menu"], open_history), (L["copy_board"], copy_board)]
        lang = [(L["menu_lang_ui"], lang_items()), (L["menu_lang_game"], game_lang_items())]
        todo = [(L["sync_key"], ask_key), (L["sync_now"], lambda: syncer.kick(now=True)),
                (L["open_site"], lambda: webbrowser.open(SYNC_URL.rsplit("/api/", 1)[0]))]
        hdv_item = (L["hdv_stop"], hdv_close) if hdv["session"] else (L["hdv_start"].format(k=tr.hdv_key), hdv_start)
        hdv_keys = [(("✓ " if tr.hdv_key == k else "    ") + k, lambda k=k: hdv_set_key(k)) for k in HDV_KEYS]
        tools = [hdv_item, (L["hdv_key"], hdv_keys), (("✓ " if tr.hdv_auto else "    ") + L["hdv_auto"], flip_hdv_auto), None, *rec_items(), (L["fights_menu"], fight_items()), None,
                 (("✓ " if tr.capture_game_only else "    ") + L["capture_game_only"], flip_capture),
                 (("✓ " if tr.auto_report else "    ") + L["auto_report"], flip_auto_report), None,
                 (L["bug_menu"], report_bug), None, (L["clear"], clear)]
        install = ((L["update_menu"].format(v=update_state["v"]), apply_update) if update_state["v"]
                   else (L["check_update"], lambda: updater.check_now()))
        update = (L["menu_updates"], [install, None, (("✓ " if tr.auto_update else "    ") + L["auto_update"], flip_auto_update)])
        menu_at(e, [*(rec_items() + [None] if RECORDER.active else []),
                    (L["layout"], display), (L["combat_menu"], combat), (L["kina_menu"], kina_items()),
                    (L["menu_lang"], lang), (L["menu_todo"], todo), (L["menu_tools"], tools), None,
                    update, *([(L["to_tray"], toggle_visible)] if tray["icon"] else []), (L["quit"], quit_)])

    def rec_items():
        if RECORDER.active:
            return [(L["rec_mark"].format(n=RECORDER.marks + 1), rec_mark), (L["rec_stop"], rec_stop)]
        return [(L["rec_start"], rec_start)] + ([(L["rec_show"], rec_show)] if RECORDER.path else [])

    def fight_items():
        def toggle():
            FIGHTS.enabled = tr.record_fights = not tr.record_fights
            dirty["v"] = True
            draw()

        def open_dir():
            import subprocess
            os.makedirs(FIGHTS_DIR, exist_ok=True)
            subprocess.Popen(f'explorer "{FIGHTS_DIR}"')
        def toggle_all():
            FIGHTS.all_kinds = tr.record_all_fights = not tr.record_all_fights
            dirty["v"] = True
            draw()
        return [(("✓ " if tr.record_fights else "") + L["fights_on"], toggle),
                (("✓ " if tr.record_all_fights else "") + L["fights_all"], toggle_all), (L["fights_open"], open_dir)]

    def rec_start():
        RECORDER.start()
        draw()
        root.after(1000, rec_tick)

    def rec_tick():
        """Compte à rebours en bas de l'overlay ; l'enregistrement s'arrête seul au bout de 5 min."""
        if not RECORDER.active:
            return
        if RECORDER.remaining() == 0:
            return rec_stop()
        draw()
        root.after(1000, rec_tick)

    def rec_mark():
        RECORDER.mark()
        draw()

    def rec_stop():
        RECORDER.stop()
        info_state["v"] = ("rec_saved", time.time() + 6)
        root.after(6200, draw)
        draw()

    def rec_show():
        import subprocess
        subprocess.Popen(f'explorer /select,"{RECORDER.path}"')

    def combat_items():
        """Réglages du tableau de combat, comme dans NotMeter : colonnes, formats, couleurs, lignes, taille, temps gardé
        après le combat, et la reprise des réglages de NotMeter."""
        cfg = tr.combat

        def flip(key):
            def do():
                cfg[key] = not cfg[key]; dirty["v"] = True; draw()
            return do

        def put(key, value):
            def do():
                cfg[key] = value
                LIVE.keep = cfg["keep"]
                dirty["v"] = True; draw()
            return do

        def from_notmeter():
            found = notmeter_combat_settings()
            if found:
                cfg.update(found)
                LIVE.keep = cfg["keep"]
            info_state["v"] = ("combat_imported" if found else "combat_no_notmeter", time.time() + 8)
            root.after(8200, draw)
            dirty["v"] = True; draw()

        mark = lambda on: "✓ " if on else "    "
        return [(mark(cfg["damage"]) + L["c_damage"], flip("damage")), (mark(cfg["dps"]) + L["c_dps"], flip("dps")),
                (mark(cfg["share"]) + L["c_share"], flip("share")),
                (mark(cfg["share_basis"] == "group") + L["c_basis_group"], put("share_basis", "group")),
                (mark(cfg["share_basis"] == "boss") + L["c_basis_boss"], put("share_basis", "boss")), None,
                (mark(cfg["dps_full"]) + L["c_dps_full"], flip("dps_full")), (mark(cfg["damage_short"]) + L["c_damage_short"], flip("damage_short")),
                (mark(cfg["class_colors"]) + L["c_class_colors"], flip("class_colors")),
                (mark(cfg.get("class_icons", True)) + L["c_class_icons"], flip("class_icons")),
                (mark(cfg["power"]) + L["c_power"], flip("power")), (mark(cfg.get("raid")) + L["c_raid"], flip("raid")), None,
                *[(mark(cfg["rows"] == n) + L["c_rows"].format(n=n), put("rows", n)) for n in (5, 7, 10)], None,
                *[(mark(cfg["width"] == n) + L["c_width"].format(n=n), put("width", n)) for n in (300, 330, 400)],
                *[(mark(cfg["row_h"] == n) + L["c_row_h"].format(n=n), put("row_h", n)) for n in (20, 22, 26)], None,
                *[(mark(cfg["keep"] == n) + (L["c_keep"].format(n=n) if n else L["c_keep_next"]), put("keep", n)) for n in (10, 30, 60, 0)],
                None, (L["c_import"], from_notmeter)]

    def kina_items():
        def toggle():
            tr.show_kina = not tr.show_kina; tr.kina_show_chosen = True; dirty["v"] = True; draw()

        def cap(n):
            tr.kina_cap = n; dirty["v"] = True; draw()

        def reset():
            tr.kina_today()[tr.char or "?"] = 0; dirty["v"] = True; draw()
        caps = [(("✓ " if tr.kina_cap == n else "    ") + L["kina_cap"].format(n=kfmt(n)), lambda n=n: cap(n))
                for n in (1_000_000, 2_000_000, 3_000_000, 5_000_000)]
        return [(("✓ " if tr.show_kina else "    ") + L["kina_show"], toggle), None, *caps, None, (L["kina_reset"], reset)]

    def hide_items():
        def toggle():
            tr.auto_hide = not tr.auto_hide; dirty["v"] = True

        def delay(n):
            tr.hide_after = n; tr.auto_hide = True; dirty["v"] = True
        delays = [(("✓ " if tr.auto_hide and tr.hide_after == n else "    ") + L["hide_after"].format(n=n), lambda n=n: delay(n)) for n in HIDE_DELAYS]
        return [(("✓ " if tr.auto_hide else "    ") + L["hide_on"], toggle), None, *delays]

    def layout_items():
        """Le dernier monstre (cercle, barre ou une ligne), la liste des précédents, la largeur des vues Familiers et Récolte."""
        cur = tr.layout or "rings"
        mark = lambda on: "✓ " if on else "    "

        def flip_list():
            tr.show_list = not tr.show_list; dirty["v"] = True; draw()

        def width(n):
            tr.width = n; dirty["v"] = True; draw()

        def flip_toast():
            tr.gather_toast = not tr.gather_toast; dirty["v"] = True; draw()

        def flip_pet_toast():
            tr.pet_toast = not tr.pet_toast; dirty["v"] = True; draw()

        def flip_ready():
            tr.ready_hint = not tr.ready_hint; dirty["v"] = True
            ready_tick()  # la ligne apparaît (ou s'efface) tout de suite
            draw()

        def flip_aggro():
            tr.aggro_hint = not tr.aggro_hint; dirty["v"] = True
            aggro_tick()
            draw()

        def flip_farm():
            tr.farm_rates = not tr.farm_rates; dirty["v"] = True; draw()

        def reset_farm():  # rendement de la session : on repart de maintenant
            tr.farm = Tracker.new_farm()
            info_state["v"] = ("farm_reset_done", time.time() + 4)
            root.after(4200, draw)
            draw()
        return [*[(mark(cur == k) + L["layout_" + k], lambda k=k: set_layout(k)) for k in ("rings", "bar", "mini")], None,
                (mark(tr.show_list) + L["layout_list"], flip_list), None,
                *[(mark(tr.width == n) + L["layout_width"].format(n=n), lambda n=n: width(n)) for n in (270, 300, 330)], None,
                (mark(tr.gather_toast) + L["layout_gather_toast"], flip_toast),
                (mark(tr.pet_toast) + L["layout_pet_toast"], flip_pet_toast),
                (mark(tr.ready_hint) + L["layout_ready"], flip_ready),
                (mark(tr.aggro_hint) + L["layout_aggro"], flip_aggro),
                (mark(aura["placing"]) + L["layout_auras"], lambda: aura_place(not aura["placing"])), None,
                (mark(tr.farm_rates) + L["layout_farm"], flip_farm), (mark(False) + L["farm_reset"], reset_farm)]

    def set_layout(name):
        tr.layout = name
        dirty["v"] = True
        draw()

    def theme_items():
        cur = tr.theme or "abysse"
        return [(("✓ " if cur == k else "    ") + t["label"], lambda k=k: set_theme(k)) for k, t in THEMES.items()]

    def set_theme(name):
        nonlocal ABYSS, RIM, AETHER, GOLD, ROSE, PEARL, MIST, DONE
        tr.theme = name
        ABYSS, RIM, AETHER, GOLD, ROSE, PEARL, MIST, DONE = palette(name)
        root.configure(bg=ABYSS)
        cv.configure(bg=ABYSS)
        dirty["v"] = True
        draw()

    def apply_update():
        if updater.apply():
            quit_()

    def game_lang_items():
        # от языка клиента зависят имена питомцев; обычно он определяется по чату сам
        mark = lambda code: ("✓ " if tr.game_lang == code else "    ")
        detected = tr.ocr_lang.split("-")[0] if tr.ocr_lang else None
        auto = L["detect"] + (f" ({GAME_LANGS.get(detected, detected)})" if detected else "")
        items = [(mark(None) + auto, lambda: set_game_lang(None)), None]
        return items + [(mark(c) + n, lambda c=c: set_game_lang(c)) for c, n in GAME_LANGS.items()]

    def set_game_lang(code):
        tr.game_lang = code
        dirty["v"] = True
        draw()

    def lang_items():
        mark = lambda code: ("✓ " if tr.ui_lang == code else "    ")
        return [(mark(None) + L["auto"], lambda: set_lang(None)), None,
                (mark("fr") + "Français", lambda: set_lang("fr")),
                (mark("en") + "English", lambda: set_lang("en")),
                (mark("ru") + "Русский", lambda: set_lang("ru"))]

    def set_lang(code):
        nonlocal L
        tr.ui_lang = code
        L = lang_table()
        dirty["v"] = True
        draw()

    def context(e):
        mid = next((m for y0, y1, m in hits if y0 <= e.y < y1), None)
        if mid is None:
            return main_menu(e)

        def rename():
            root.attributes("-topmost", False)
            s = simpledialog.askstring(L["rename_title"], f"ID {mid}:", initialvalue=tr.names.get(mid, ""), parent=root)
            root.attributes("-topmost", True)
            if s is not None:
                tr.rename(mid, s.strip()); dirty["v"] = True; draw()

        def hide():
            tr.hidden.add(mid); dirty["v"] = True; draw()

        menu_at(e, [(L["rename"], rename), (L["hide"], hide), None,
                    (L["clear"], lambda: (tr.recent.clear(), draw())), (L["quit"], quit_)])

    cv.bind("<Button-3>", context)

    learner = None
    try:
        learner = NameLearner(events.put, tr)
    except Exception as e:
        log("name learner:", repr(e))

    def emit(ev):
        events.put(ev)
        if ev[0] == "gain" and learner:
            learner.on_gain(ev[1], ev[2])

    syncer = Syncer(tr, lambda st: events.put(("sync", st)))

    def ask_key():
        root.attributes("-topmost", False)
        s = simpledialog.askstring(L["sync_key_title"], L["sync_key_prompt"], initialvalue=tr.sync_key or "", parent=root)
        root.attributes("-topmost", True)
        if s is not None:
            tr.sync_key = s.strip() or None
            tr.save()
            if tr.synced and not tr.synced.startswith("site"):
                syncer.kick(now=True)
            else:
                syncer.pull(lambda lv, pt: events.put(("site_state", lv, pt)))
            syncer.pull_settings(syncer.on_settings)

    bug_win ={"w": None, "status": None, "send": None}

    def report_bug():
        """⋯ → Outils → « Signaler un bug… » : ta description et le journal anonymisé vers Aion 2 Todo (sans clé : une copie
        sur ce PC, dossier ouvert)."""
        if bug_win["w"] is not None and bug_win["w"].winfo_exists():
            bug_win["w"].lift()
            return
        win = bug_win["w"] = tk.Toplevel(root)
        win.title(L["bug_title"])
        win.configure(bg=ABYSS)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        tk.Label(win, text=L["bug_prompt"], bg=ABYSS, fg=PEARL, font=f_tip, justify="left", wraplength=400).pack(anchor="w", padx=12, pady=(12, 6))
        box = tk.Text(win, width=56, height=8, bg=RIM, fg=PEARL, insertbackground=PEARL, font=f_tip, relief="flat", wrap="word")
        box.pack(padx=12)
        box.focus_set()
        status = bug_win["status"] = tk.Label(win, text=L["bug_note"], bg=ABYSS, fg=MIST, font=f_tip, justify="left", wraplength=400)
        status.pack(anchor="w", padx=12, pady=6)
        row = tk.Frame(win, bg=ABYSS)
        row.pack(anchor="e", padx=12, pady=(0, 12))

        def send():
            text = box.get("1.0", "end").strip()
            if not text:
                status.config(text=L["bug_empty"], fg=ROSE)
                return
            go.config(state="disabled")
            status.config(text=L["bug_sending"], fg=MIST)
            report = bug_report(tr, text)
            key = (tr.sync_key or "").strip()
            threading.Thread(target=lambda: events.put(("bug", send_bug(report, key))), daemon=True).start()

        go = bug_win["send"] = tk.Button(row, text=L["bug_send"], command=send, bg=AETHER, fg=ABYSS, relief="flat", padx=12)
        go.pack(side="right")
        tk.Button(row, text=L["bug_cancel"], command=win.destroy, bg=ABYSS, fg=MIST, relief="flat", padx=12).pack(side="right", padx=6)
        win.bind("<Escape>", lambda e: win.destroy())

    def bug_done(result):
        win, status = bug_win["w"], bug_win["status"]
        kind, what = result
        if kind == "saved":
            try:
                os.startfile(os.path.dirname(what))
            except OSError:
                pass
        if win is None or not win.winfo_exists():
            return
        if kind == "sent":
            status.config(text=L["bug_sent"].format(id=what), fg=DONE)
            win.after(4000, win.destroy)
        else:
            status.config(text=L["bug_saved"].format(path=what), fg=GOLD)
            bug_win["send"].config(state="normal")

    updater = Updater(lambda st: events.put(("update", st)))

    syncer.on_settings = lambda updated, s: events.put(("settings", updated, s))
    syncer.pull_settings(syncer.on_settings)  # réglages changés sur ton autre PC depuis ton dernier passage ici

    if not tr.sync_key:
        events.put(("sync", ("nokey", None)))
    elif tr.synced and not tr.synced.startswith("site"):
        syncer.kick(now=True)  # renvoie la dernière collection connue dès le lancement
    else:
        syncer.pull(lambda lv, pt: events.put(("site_state", lv, pt)))

    def sniffer():
        if not npcap_installed():
            log("npcap не найден")
            events.put(("problem", ("npcap_title", "npcap_hint", NPCAP_URL)))
            return
        try:
            run_sniffer(emit, tr.capture_game_only)
        except Exception as e:
            log("sniffer:", repr(e))
            events.put(("conn", False))
            events.put(("problem", ("sniff_title", "sniff_hint", None)))

    start_tray()
    draw()
    # La lecture du trafic démarre une fois la fenêtre affichée : l'import de scapy (dans son fil) ne dispute plus le
    # processeur au dessin de la première vue (un seul fil Python avance à la fois).
    root.after(300, lambda: threading.Thread(target=sniffer, daemon=True).start())
    root.after(100, pump)
    root.after(250, hide_tick)
    root.after(500, live_tick)
    root.after(700, aura_tick)
    root.after(3000, autosave)
    root.protocol("WM_DELETE_WINDOW", quit_)
    root.mainloop()


def selftest():
    """Проверка окружения; результат - в aion2_pet_tracker.log рядом с программой."""
    log("selftest: npcap", npcap_installed(), "| data", DATA_DIR, "| names", {k: len(v) for k, v in load_shared_names().items()})
    try:
        load_scapy()  # comme la capture : scapy limité à ses couches utiles (la compilation vérifie qu'il se charge ainsi)
        from scapy.all import conf, sniff, AsyncSniffer, IP, TCP, Raw  # noqa: F401
        log("selftest: interfaces", [i.name for i in conf.ifaces.values() if i.ip])
    except Exception as e:
        log("selftest: scapy FAIL", repr(e))
    try:
        from PIL import Image, ImageDraw, ImageFont
        import winocr
        img = Image.new("RGB", (900, 80), "black")
        font = ImageFont.truetype("segoeui.ttf", 36)
        ImageDraw.Draw(img).text((10, 15), "Спарки: получены очки духа x1", fill="white", font=font)
        for lang in ocr_languages():
            text = " | ".join(l["text"] for l in winocr.recognize_pil_sync(img, lang).get("lines", []))
            log(f"selftest: ocr {lang}: {text}")
    except Exception as e:
        log("selftest: ocr FAIL", repr(e))
    log("selftest: game window", find_game_window())


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--replay":
        replay(sys.argv[2])
    elif len(sys.argv) > 2 and sys.argv[1] == "--fights":
        FIGHTS.all_kinds = "--all" in sys.argv  # diagnostic : écrire aussi les combats ordinaires, pour voir leur type
        replay_fights(sys.argv[2], sys.argv[sys.argv.index("--me") + 1] if "--me" in sys.argv else None)
    elif "--selftest" in sys.argv:
        selftest()
    else:
        run_overlay()
